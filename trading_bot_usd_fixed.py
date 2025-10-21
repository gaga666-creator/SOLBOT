import requests
import time
import logging
import os
import base64
import datetime
from dotenv import load_dotenv

# 从 solders 库导入必要的 Solana 类型
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

# 从 solana-py 库导入 RPC 客户端
from solana.rpc.api import Client
from solana.rpc.types import TxOpts, Commitment

# --- 1. 加载配置和常量 ---

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("bot.log"), # 记录到文件
        logging.StreamHandler()        # 打印到控制台
    ]
)

# 从环境变量中读取配置
# (在 Render 中, 我们将使用 "Environment" 功能)
RPC_URL = os.getenv("RPC_ENDPOINT")
PRIVATE_KEY_STR = os.getenv("WALLET_SECRET_KEY")
BIRDEYE_API_KEY = os.getenv("BIRDEYE_API_KEY")
TOKEN_MINT_STR = os.getenv("TOKEN_MINT")

# 检查核心配置是否齐全
if not all([RPC_URL, PRIVATE_KEY_STR, BIRDEYE_API_KEY, TOKEN_MINT_STR]):
    logging.error("ERROR: Missing required environment variables. Please check Environment.")
    logging.error("Required: RPC_ENDPOINT, WALLET_SECRET_KEY, BIRDEYE_API_KEY, TOKEN_MINT")
    exit(1)

# (!!!) 解决方案：使用 Helius 的 REST API 域名 (!!!)
# Helius RPC 网址 (用于发送交易): mainnet.helius-rpc.com
# Helius REST 网址 (用于 Jupiter 代理): mainnet.helius.xyz

if "helius-rpc.com" not in RPC_URL:
    logging.warning("WARNING: You are not using a Helius RPC. The Jupiter API proxy may fail.")
    logging.warning("Using standard 'quote-api.jup.ag' as fallback.")
    JUPITER_QUOTE_API = "https://quote-api.jup.ag/v6/quote"
    JUPITER_SWAP_API = "https://quote-api.jup.ag/v6/swap"
else:
    try:
        # 智能地解析你的 RPC_ENDPOINT，只提取 ?api-key=... 部分
        if "?" not in RPC_URL:
            raise ValueError("Helius RPC URL seems to be missing the '?api-key=...' part.")
        
        query_string = RPC_URL.split("?", 1)[1] 
        api_key_param = "?" + query_string 
        
        # (!!!) 使用正确的 Helius REST API 基础网址 (!!!)
        HELIUS_REST_BASE = "https://mainnet.helius.xyz" 
        
        # 构建 Helius 代理的 Jupiter V6 路径
        JUPITER_QUOTE_API = f"{HELIUS_REST_BASE}/v6/quote{api_key_param}"
        JUPITER_SWAP_API = f"{HELIUS_REST_BASE}/v6/swap{api_key_param}"
        
        logging.info(f"Using Helius REST proxy: {HELIUS_REST_BASE}/v6/...")
        
    except Exception as e:
        logging.error(f"Failed to parse RPC_ENDPOINT for Helius proxy: {e}")
        logging.error("Using standard 'quote-api.jup.ag' as fallback.")
        JUPITER_QUOTE_API = "https://quote-api.jup.ag/v6/quote"
        JUPITER_SWAP_API = "https://quote-api.jup.ag/v6/swap"


# --- 2. 定义常量和加载参数 ---

# Solana Mints
SOL_MINT_PUBKEY = Pubkey.from_string("So11111111111111111111111111111111111111112")
TOKEN_MINT_PUBKEY = Pubkey.from_string(TOKEN_MINT_STR)

# 机器人逻辑参数
try:
    TARGET_RATIO = float(os.getenv("PROPORTION", "1.01"))
    DEVIATION_THRESHOLD = float(os.getenv("DEVIATION_THRESHOLD", "0.05"))
    SOL_TRADE_AMOUNT = float(os.getenv("TRADE_AMOUNT_SOL", "0.01"))
    SOL_REFRESH_AMOUNT = 0.001 
    MIN_SOL_BALANCE = 0.02     
    
    CHECK_INTERVAL_HOURS = int(os.getenv("CHECK_INTERVAL_HOURS", "1"))
    REFRESH_INTERVAL_HOURS = int(os.getenv("REFRESH_INTERVAL_HOURS", "24"))
    
    CHECK_INTERVAL_SEC = CHECK_INTERVAL_HOURS * 3600
    ERROR_SLEEP_SEC = 60 * 5 

except ValueError as e:
    logging.error(f"ERROR: Invalid format for parameters in .env file. Check Environment. Error: {e}")
    exit(1)

# 其他
LAMPORTS_PER_SOL = 1_000_000_000

# 记录启动配置
logging.info("--- Bot Configuration Loaded ---")
logging.info(f"Target Ratio (PROPORTION): {TARGET_RATIO}")
logging.info(f"Deviation Threshold (DEVIATION_THRESHOLD): {DEVIATION_THRESHOLD:.2%}")
logging.info(f"Token Mint: {TOKEN_MINT_STR}")


# --- 3. 辅助函数 ---

def load_wallet() -> Keypair:
    """从 Base58 私钥字符串加载钱包"""
    try:
        return Keypair.from_base58_string(PRIVATE_KEY_STR)
    except Exception as e:
        logging.error(f"Failed to load wallet. Check WALLET_SECRET_KEY in Environment. Error: {e}")
        exit(1)

def get_sol_price() -> float:
    """从 CoinGecko 获取 SOL/USD 价格"""
    try:
        url = "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd"
        response = requests.get(url)
        response.raise_for_status() 
        return response.json()["solana"]["usd"]
    except Exception as e:
        logging.error(f"Failed to get SOL price from CoinGecko: {e}")
        raise

def get_token_price(mint: Pubkey) -> float:
    """从 Birdeye (V3 API) 获取代币/USD 价格"""
    try:
        url = f"https://public-api.birdeye.so/defi/v3/token/market-data?address={str(mint)}"
        headers = {"X-API-KEY": BIRDEYE_API_KEY}
        response = requests.get(url, headers=headers)
        response.raise_for_status() 
        data = response.json()
        
        if data.get("success") and data.get("data") and "price" in data["data"]:
            return data["data"]["price"]
        else:
            raise Exception(f"Birdeye V3 API did not return price data.")
            
    except Exception as e:
        logging.error(f"Failed to get token {mint} price (V3 API): {e}")
        raise

def get_sol_balance(client: Client, wallet_pubkey: Pubkey) -> float:
    """获取钱包的 SOL 余额 (单位：SOL)"""
    try:
        balance_lamports = client.get_balance(wallet_pubkey).value
        return balance_lamports / LAMPORTS_PER_SOL
    except Exception as e:
        logging.error(f"Failed to get SOL balance: {e}")
        raise

def execute_swap(
    client: Client, 
    wallet: Keypair, 
    input_mint: Pubkey, 
    output_mint: Pubkey, 
    amount_lamports: int, 
    swap_mode: str = "ExactIn"
):
    """
    使用 Jupiter V6 API (通过 Helius REST 代理) 执行交易。
    """
    logging.info(f"Attempting {swap_mode} swap via Jupiter: {amount_lamports} lamports, {input_mint} -> {output_mint}")

    try:
        # --- 步骤 1: 获取报价 (Get Quote) ---
        logging.info("Getting Jupiter quote...")
        quote_params = {
            "inputMint": str(input_mint),
            "outputMint": str(output_mint),
            "amount": amount_lamports,
            "swapMode": swap_mode,
            "slippageBps": 50 
        }
        
        quote_response = requests.get(JUPITER_QUOTE_API, params=quote_params)
        quote_response.raise_for_status()
        quote_data = quote_response.json()
        
        logging.info("Quote received successfully.")

        # --- 步骤 2: 获取交换事务 (Get Swap Transaction) ---
        logging.info("Building swap transaction...")
        swap_payload = {
            "userPublicKey": str(wallet.pubkey()),
            "quoteResponse": quote_data,
            "wrapAndUnwrapSol": True,
        }
        
        swap_response = requests.post(JUPITER_SWAP_API, json=swap_payload)
        swap_response.raise_for_status()
        swap_data = swap_response.json()
        
        swap_tx_b64 = swap_data["swapTransaction"]
        
        # --- 步骤 3: 签名并发送事务 ---
        logging.info("Signing transaction...")
        raw_tx = base64.b64decode(swap_tx_b64)
        tx = VersionedTransaction.from_bytes(raw_tx)
        signed_tx = wallet.sign_transaction(tx)
        
        logging.info("Sending transaction to network...")
        
        tx_sig = client.send_transaction(
            signed_tx,
            opts=TxOpts(
                skip_preflight=True, 
                preflight_commitment=Commitment("Confirmed")
            )
        ).value
        
        logging.info(f"Transaction sent! Signature: {tx_sig}")
        logging.info(f"View on Solscan: https://solscan.io/tx/{tx_sig}")
        
        # --- 步骤 4: 确认事务 ---
        logging.info("Waiting for transaction confirmation...")
        client.confirm_transaction(tx_sig, commitment=Commitment("Confirmed"))
        
        logging.info(f"Transaction {tx_sig} confirmed!")
        return tx_sig

    except Exception as e:
        logging.error(f"Jupiter swap execution failed: {e}")
        if hasattr(e, 'response') and e.response is not None:
             logging.error(f"API Response: {e.response.text}")
        raise

# --- 4. 主循环 ---

def main():
    logging.info("Starting peg bot...")
    
    try:
        client = Client(RPC_URL)
        wallet = load_wallet()
        logging.info(f"Wallet loaded successfully. Address: {wallet.pubkey()}")
    except Exception as e:
        logging.error(f"Initialization failed: {e}")
        return

    last_refresh_time = datetime.datetime.now()

    while True:
        try:
            now = datetime.datetime.now()
            time_since_refresh = (now - last_refresh_time).total_seconds()
            is_refresh_time = time_since_refresh > (REFRESH_INTERVAL_HOURS * 3600)

            logging.info("Fetching latest prices...")
            sol_price = get_sol_price()
            token_price = get_token_price(TOKEN_MINT_PUBKEY) 
            
            logging.info(f"Prices: SOL = ${sol_price:.4f}, TOKEN = ${token_price:.4f}")

            expected_price = sol_price * TARGET_RATIO
            deviation = (token_price - expected_price) / expected_price
            
            logging.info(f"Target Price: ${expected_price:.4f}, Actual Price: ${token_price:.4f}")
            logging.info(f"Price Deviation: {deviation:.2%}")

            input_mint, output_mint, amount_lamports, swap_mode, reason = None, None, 0, "ExactIn", None
            
            trade_amount_lamports = int(SOL_TRADE_AMOUNT * LAMPORTS_PER_SOL)
            refresh_amount_lamports = int(SOL_REFRESH_AMOUNT * LAMPORTS_PER_SOL)

            if abs(deviation) > DEVIATION_THRESHOLD:
                if deviation < 0:
                    reason = f"Negative deviation ({deviation:.2%}), buying TOKEN"
                    input_mint = SOL_MINT_PUBKEY
                    output_mint = TOKEN_MINT_PUBKEY
                    amount_lamports = trade_amount_lamports
                    swap_mode = "ExactIn"
                
                elif deviation > 0:
                    reason = f"Positive deviation ({deviation:.2%}), selling TOKEN"
                    input_mint = TOKEN_MINT_PUBKEY
                    output_mint = SOL_MINT_PUBKEY
                    amount_lamports = trade_amount_lamports 
                    swap_mode = "ExactOut"
                
            elif is_refresh_time:
                reason = f"{REFRESH_INTERVAL_HOURS}-hour pool refresh"
                input_mint = SOL_MINT_PUBKEY
                output_mint = TOKEN_MINT_PUBKEY
                amount_lamports = refresh_amount_lamports
                swap_mode = "ExactIn"

            if reason:
                logging.info(f"Triggering trade: {reason}")
                
                sol_balance = get_sol_balance(client, wallet.pubkey())
                logging.info(f"Current SOL balance: {sol_balance:.6f} SOL")
                
                if sol_balance < MIN_SOL_BALANCE:
                    logging.warning(f"SOL balance ({sol_balance}) is below threshold ({MIN_SOL_BALANCE}). Skipping trade.")
                else:
                    execute_swap(
                        client, 
                        wallet, 
                        input_mint, 
                        output_mint, 
                        amount_lamports, 
                        swap_mode
                    )
                    last_refresh_time = datetime.datetime.now()

            else:
                logging.info("Deviation within threshold. No trade needed.")
                if is_refresh_time:
                    last_refresh_time = datetime.datetime.now()
                    logging.info("Refresh time reached, no action taken, resetting timer.")

            logging.info(f"Loop complete. Sleeping for {CHECK_INTERVAL_HOURS} hour(s)...")
            time.sleep(CHECK_INTERVAL_SEC)

        except Exception as e:
            logging.error(f"An error occurred in the main loop: {e}")
            logging.info(f"Sleeping for {ERROR_SLEEP_SEC} seconds before retry...")
            time.sleep(ERROR_SLEEP_SEC)

if __name__ == "__main__":
    main()