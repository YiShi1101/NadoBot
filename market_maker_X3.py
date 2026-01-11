import time
import requests
import json
import hmac
import hashlib
import ccxt
from web3 import Web3
from eth_account import Account
from eth_account.messages import encode_typed_data
import config
import nado_utils

# ==========================================
# 0. 全局配置与初始化
# ==========================================

# 1. 价格偏差修正 (手动调整)
# 如果发现一直买不到，可以填 1.0 或 2.0；如果正常就填 0.0
MANUAL_OFFSET = 1.5

# 2. 动态平衡力度
SKEW_STRENGTH = 0.0025 

# 3. 最小保留价差
MIN_SPREAD_LIMIT = -0.0003

# 连接设置
w3 = Web3(Web3.HTTPProvider("https://rpc-gel.inkonchain.com"))
account = Account.from_key(config.NADO_PRIVATE_KEY)
nado_address = account.address
print(f"🔗 正在启动... 钱包地址: {nado_address}")

# 初始化币安
try:
    binance = ccxt.binanceusdm({
        'apiKey': config.BINANCE_API_KEY,
        'secret': config.BINANCE_SECRET,
        'enableRateLimit': True,
        'timeout': 30000,
        'options': {'adjustForTimeDifference': True},
        'proxies': {
            'http': 'http://127.0.0.1:17890',
            'https': 'http://127.0.0.1:17890',
        }
    })
    binance.load_markets()
    print("✅ 币安 API 连接成功")
except Exception as e:
    print(f"❌ 币安连接初始化失败: {e}")
    exit()

NADO_ARCHIVE_URL = "https://archive.prod.nado.xyz/v1"
last_seen_trade_idx = 0

# ==========================================
# 1. 核心工具函数
# ==========================================

def get_subaccount_id():
    try:
        sub_name = "default".encode('utf-8').ljust(12, b'\0')
        addr_bytes = bytes.fromhex(nado_address.replace("0x", ""))
        return "0x" + (addr_bytes + sub_name).hex()
    except:
        return None

def get_binance_data():
    try:
        ticker = binance.fetch_ticker(f"{config.SYMBOL}/USDT:USDT")
        price = ticker['last']
        balance = binance.fetch_balance()
        positions = balance['info']['positions']
        short_amount = 0.0
        for p in positions:
            if p['symbol'] == f"{config.SYMBOL}USDT" and float(p['positionAmt']) != 0:
                short_amount = float(p['positionAmt'])
        return price, short_amount
    except:
        return None, 0

def get_nado_position():
    url = f"{config.NADO_GATEWAY_URL}/query?type=subaccount_info"
    subaccount_id = get_subaccount_id()
    if not subaccount_id: return 0.0
    try:
        res = requests.post(url, json={"type": "subaccount_info", "subaccount": subaccount_id}, timeout=5)
        if res.status_code != 200: return 0.0
        data = res.json()
        balances = data.get('data', {}).get('perp_balances', []) or data.get('perp_balances', [])
        for item in balances:
            if item.get('product_id') == config.NADO_PRODUCT_ID:
                return int(item['balance']['amount']) / 1e18
        return 0.0
    except:
        return 0.0

def get_open_orders():
    url = f"{config.NADO_GATEWAY_URL}/query?type=subaccount_orders"
    subaccount_id = get_subaccount_id()
    if not subaccount_id: return None
    try:
        res = requests.post(url, json={"type": "subaccount_orders", "sender": subaccount_id, "product_id": config.NADO_PRODUCT_ID}, timeout=10)
        if res.status_code != 200: return None 
        data = res.json()
        return data.get("data", {}).get("orders", []) or data.get("orders", []) or []
    except:
        return None

def check_recent_fills():
    global last_seen_trade_idx
    subaccount_id = get_subaccount_id()
    if not subaccount_id: return None
    try:
        res = requests.post(NADO_ARCHIVE_URL, json={"matches": {"subaccounts": [subaccount_id], "product_ids": [config.NADO_PRODUCT_ID], "limit": 1}}, timeout=10)
        data = res.json()
        if 'matches' not in data or not data['matches']: return None
        latest_match = data['matches'][0]
        current_idx = int(latest_match['submission_idx'])
        
        # 只有这里会打印：成交时！
        if last_seen_trade_idx != 0 and current_idx > last_seen_trade_idx:
            direction = "买入" if float(latest_match['amount']) > 0 else "卖出"
            size = abs(float(latest_match['amount']) / 1e18)
            price = float(latest_match['price_x18']) / 1e18
            print(f"\n🔔 成交提醒: {direction} {size:.3f} ETH @ ${price:.2f}") # 重点高亮
            
        last_seen_trade_idx = max(last_seen_trade_idx, current_idx)
        return float(latest_match['price_x18']) / 1e18
    except:
        return None

def place_nado_order_with_retry(price, amount):
    """智能挂单：包含 Post-Only 自动修复功能"""
    url = f"{config.NADO_GATEWAY_URL}/execute"
    subaccount_id = get_subaccount_id()
    
    # 内部发送函数
    def send_req(target_price):
        tick_size = 100000000000000000 
        price_x18 = int(round((target_price * 1e18) / tick_size) * tick_size)
        size_inc = 1000000000000000 
        amount_x18 = int(round((amount * 1e18) / size_inc) * size_inc)
        if amount_x18 == 0: return None, "Size 0"

        try:
            nonce = str(int(nado_utils.get_nonce()))
            appendix = str(int(nado_utils.get_appendix(is_post_only=True)))
        except:
            nonce = str(int(time.time()*1000)); appendix="0"
            
        order = {
            "sender": subaccount_id, "product_id": config.NADO_PRODUCT_ID,
            "priceX18": str(price_x18), "amount": str(amount_x18),
            "expiration": str(int(time.time())+30), "nonce": nonce, "appendix": appendix
        }
        try:
            sig = nado_utils.sign_order(order)
            payload = {"place_order": {"product_id": config.NADO_PRODUCT_ID, "order": order, "signature": sig}}
            return requests.post(url, json=payload, timeout=5).json(), None
        except Exception as e:
            return None, str(e)

    # 第一次尝试
    res, err = send_req(price)
    if res and res.get("status") == "success":
        return # 成功，保持安静

    # 错误处理与重试
    err_msg = res.get('error', '') if res else err
    if "Post-only" in err_msg or "crosses the book" in err_msg:
        # 自动调整价格：买单减价，卖单加价
        new_price = price - 0.5 if amount > 0 else price + 0.5
        # print(f"\r⚠️ 价格穿仓，自动调整为 {new_price} 重试...", end="") 
        
        res2, err2 = send_req(new_price)
        if res2 and res2.get("status") == "success":
            return # 重试成功
            
    # 如果真的失败了，才打印
    # print(f"\n❌ 挂单最终失败: {err_msg}") 

# ==========================================
# 2. 对冲逻辑
# ==========================================

def execute_hedge(exposure):
    if abs(exposure) < config.MAX_POSITION_ETH: return False
    print(f"\n🚨 触发对冲: 敞口 {exposure:.4f}")
    try:
        side = 'sell' if exposure > 0 else 'buy'
        binance.create_market_order(f"{config.SYMBOL}/USDT:USDT", side, abs(exposure))
        print(f"✅ 对冲完成")
        return True
    except Exception as e:
        print(f"❌ 对冲失败: {e}")
        return False

# ==========================================
# 3. 主循环 (安静/高效版)
# ==========================================

print("🚀 机器人已静默运行... (Ctrl+C 停止)")
last_check_price = 0

while True:
    try:
        # 获取数据
        check_recent_fills() # 检查成交
        binance_price, binance_short = get_binance_data()
        
        if binance_price is None:
            time.sleep(2); continue
            
        nado_pos = get_nado_position()
        
        # 优先对冲
        if execute_hedge(nado_pos + binance_short):
            time.sleep(2); continue

        # 检查挂单
        open_orders = get_open_orders()
        if open_orders is None:
            time.sleep(config.REFRESH_INTERVAL); continue
            
        # 状态栏 (只在底部刷新，不换行)
        status = "🟢 正常"
        if len(open_orders) > 0: status = f"⏳ 挂单中({len(open_orders)})"
        
        # 动态计算
        base_price = binance_price + MANUAL_OFFSET
        pos_ratio = nado_pos / config.MAX_POSITION_ETH
        skew = pos_ratio * SKEW_STRENGTH * -1
        
        # 打印单行状态 (使用 \r 回车符)
        print(f"\r📊 {status} | 价格:{base_price:.1f} | 持仓:{nado_pos:.3f}E | 倾斜:{skew*100:.2f}%    ", end="", flush=True)

        if len(open_orders) > 0:
            time.sleep(config.REFRESH_INTERVAL)
            continue 

        # 挂单
        buy_spread = max(MIN_SPREAD_LIMIT, config.SPREAD - skew)
        sell_spread = max(MIN_SPREAD_LIMIT, config.SPREAD + skew)
        
        buy_price = round(base_price * (1 - buy_spread), 1)
        sell_price = round(base_price * (1 + sell_spread), 1)

        # 执行 (带自动重试)
        if nado_pos < config.MAX_POSITION_ETH:
            if abs(buy_price - last_check_price) > 0.5 or abs(skew) > 0.001:
                place_nado_order_with_retry(buy_price, round(config.TARGET_ORDER_SIZE/buy_price, 4))

        if nado_pos > -config.MAX_POSITION_ETH:
            if abs(sell_price - last_check_price) > 0.5 or abs(skew) > 0.001:
                place_nado_order_with_retry(sell_price, -1 * round(config.TARGET_ORDER_SIZE/sell_price, 4))

        last_check_price = base_price
        time.sleep(config.REFRESH_INTERVAL)

    except KeyboardInterrupt:
        print("\n🛑 已停止")
        break
    except Exception as e:
        time.sleep(5)