# nado_utils.py
# Nado 专用签名工具箱 - 基于主网文档 V2.0
# 作用：处理 EIP-712 签名、Nonce 生成、Appendix 构造

import time
import random
from web3 import Web3
from eth_account import Account
from eth_account.messages import encode_typed_data
import config

# ------------------------------------------------------------------
# 工具 1: 生成 Nonce (防重放随机码)
# Nado 规则 (文档 p.116): Nonce = (过期时间戳 << 20) + 随机数
# ------------------------------------------------------------------
def get_nonce():
    # 获取当前毫秒时间戳
    current_ms = int(time.time() * 1000)
    
    # 设定订单请求在 60秒 后失效 (防止网络卡顿导致旧单子意外成交)
    recv_time = current_ms + 60000 
    
    # 生成一个随机数作为尾巴
    random_part = random.randint(0, 100000)
    
    # 魔法位运算拼接
    nonce = (recv_time << 20) + random_part
    return str(nonce)

# ------------------------------------------------------------------
# 工具 2: 生成 Appendix (订单类型标志)
# Nado 规则 (文档 p.117): 需要位运算来开启 "Post-Only"
# ------------------------------------------------------------------
def get_appendix(is_post_only=True):
    # 基础版本号 = 1
    appendix = 1
    
    if is_post_only:
        # 开启只做Maker模式 (第9-10位设为3)
        # 作用：如果价格挂得不好变成了吃单，系统会自动取消，帮你省手续费
        appendix |= (3 << 9) 
        
    return str(appendix)

# ------------------------------------------------------------------
# 工具 3: 核心签名函数 (给订单盖章)
# Nado 规则 (文档 p.260): 这里的合约地址比较特殊
# ------------------------------------------------------------------
# nado_utils.py 中需要修改的函数

def sign_order(order_payload):
    # ⚠️ 1. 合约地址逻辑：下单必须用 Product ID 转成的地址
    product_address = f"0x{config.NADO_PRODUCT_ID:040x}"
    verifying_contract = Web3.to_checksum_address(product_address)

    # ⚠️ 2. 这里的 Version 必须改成 "0.0.1" (文档 p.260)
    # 之前的 "1" 是错误的，导致服务器算出来的哈希跟我们不一样
    domain_data = {
        "name": "Nado",          
        "version": "0.0.1",       # 👈 核心修正：这里必须是 0.0.1
        "chainId": config.NADO_CHAIN_ID,
        "verifyingContract": verifying_contract
    }
    
    # 下面的代码保持不变...
    message_types = {
        "Order": [
            {"name": "sender", "type": "bytes32"},
            {"name": "priceX18", "type": "int128"},
            {"name": "amount", "type": "int128"},
            {"name": "expiration", "type": "uint64"},
            {"name": "nonce", "type": "uint64"},
            {"name": "appendix", "type": "uint128"}
        ]
    }
    
    data_to_sign = order_payload.copy()
    data_to_sign['priceX18'] = int(data_to_sign['priceX18'])
    data_to_sign['amount'] = int(data_to_sign['amount'])
    data_to_sign['expiration'] = int(data_to_sign['expiration'])
    data_to_sign['nonce'] = int(data_to_sign['nonce'])
    data_to_sign['appendix'] = int(data_to_sign['appendix'])

    signable = encode_typed_data(domain_data, message_types, data_to_sign)
    acct = Account.from_key(config.NADO_PRIVATE_KEY)
    
    return acct.sign_message(signable).signature.hex()

import requests

def get_nado_position(gateway_url, address):
    """查询 Nado 账户当前的 ETH 持仓数量 (V6 真实结构适配版)"""
    
    url = f"{gateway_url}/query?type=subaccount_info"
    
    # 1. 计算 H256 ID (保持不变，这是对的)
    try:
        sub_name = "default".encode('utf-8').ljust(12, b'\0')
        addr_bytes = bytes.fromhex(address.replace("0x", ""))
        subaccount_id = "0x" + (addr_bytes + sub_name).hex()
    except Exception as e:
        print(f"⚠️ ID 计算错误: {e}")
        return 0.0

    # 2. 发送请求
    body = {
        "type": "subaccount_info",
        "subaccount": subaccount_id
    }
    
    try:
        res = requests.post(url, json=body, timeout=5)
        
        if res.status_code != 200:
            return 0.0

        data = res.json()
        inner_data = data.get('data', {})
        
        if not inner_data: return 0.0

        # 3. ⚠️ 核心修复：根据刚才的 JSON，字段名是 'perp_balances'
        # 之前的代码写成了 perp_positions，所以读不到
        balances = inner_data.get('perp_balances', [])
        
        for item in balances:
            # 寻找 ETH (ID = 4)
            if item.get('product_id') == 4:
                # 提取结构: item -> balance -> amount
                balance_obj = item.get('balance', {})
                raw_amount = int(balance_obj.get('amount', 0))
                
                # 转换精度 (18位)
                return raw_amount / 1e18
        
        return 0.0
        
    except Exception as e:
        print(f"⚠️ 网络异常: {e}")
        return 0.0