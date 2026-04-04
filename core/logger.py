import urllib.request
import urllib.error
import logging
import threading
import queue
import sys
import structlog
import json

class AsyncHTTPLogHandler(logging.Handler):
    def __init__(self, host, port):
        super().__init__()
        self.url = f"http://{host}:{port}"
        self.queue = queue.Queue(maxsize=10000)
        self.worker = threading.Thread(target=self._send_loop, daemon=True)
        self.worker.start()
        
        # 🟢 [關鍵測試] 初始化時立刻同步送出一筆，不進 Queue，確認連線是否真的通
        self.send_immediately({"event": "logger_init_test", "system": "PrayLike", "message": "Initial connection test"})

    def send_immediately(self, data_dict):
        """同步發送，用於初始化測試"""
        try:
            req = urllib.request.Request(
                self.url,
                data=json.dumps(data_dict).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=2.0) as response:
                print(f"✅ [Logger] Initial test packet sent to ELK! Status: {response.status}")
        except Exception as e:
            print(f"❌ [Logger] Initial test packet FAILED: {e}")

    def emit(self, record):
        try:
            msg = self.format(record)
            self.queue.put_nowait(msg)
        except Exception:
            pass

    def _send_loop(self):
        while True:
            msg = self.queue.get()
            try:
                req = urllib.request.Request(
                    self.url,
                    data=msg.encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST'
                )
                with urllib.request.urlopen(req, timeout=5.0) as response:
                    pass
            except Exception as e:
                # 如果背景發送失敗，PM2 logs 一定會看到這行
                print(f"❌ [Logstash HTTP Error] {e}")

def add_system_name(logger, method_name, event_dict):
    event_dict["system"] = "PrayLike"
    return event_dict

def setup_logger():
    print("🛠️ [Logger] Starting setup_logger...")
    
    # 1. 建立 Handler
    elk_handler = AsyncHTTPLogHandler(host="elk.54ucl.com", port=50000)
    console_handler = logging.StreamHandler(sys.stdout)
    
    # 2. 強制設定 Root Logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    
    # 清除所有現有的 Handler (這步非常重要，防止被 uvicorn 搶走控制權)
    while root_logger.handlers:
        root_logger.removeHandler(root_logger.handlers[0])
    
    root_logger.addHandler(console_handler)
    root_logger.addHandler(elk_handler)

    # 3. 配置 Structlog
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            add_system_name,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer()
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    print("🚀 [Logger] Setup completed successfully!")

log = structlog.get_logger("praylike")