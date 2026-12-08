"""启动入口：python run.py（默认 9100 端口）"""
import uvicorn

from app import config, version
from app.api import app

if __name__ == "__main__":
    print(version.banner())
    print(f"自动排产服务启动: http://0.0.0.0:{config.API_PORT}")
    print("嵌入页面: /    API 文档: /docs")
    uvicorn.run(app, host=config.API_HOST, port=config.API_PORT, log_level="warning")
