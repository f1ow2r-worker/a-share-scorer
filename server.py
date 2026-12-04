"""发布沙箱启动入口 —— 监听平台注入的 PORT 环境变量，绑定 0.0.0.0。

发布要求（sites 平台约束）：服务必须读 PORT 环境变量并绑 0.0.0.0；
本地开发/桌面应用不受影响（它们用 app.py 或直接 uvicorn main:app）。
"""
import os

import uvicorn

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, log_level="info")
