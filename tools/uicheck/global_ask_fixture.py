"""Local, offline UI fixture. Never imported by the production application."""
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from flask import jsonify, request
from app import app
from core import agent, model_config, stock_tools

fixture_config = tempfile.TemporaryDirectory(prefix="filinglens-model-fixture-")
model_config.CONFIG_PATH = Path(fixture_config.name) / "model.local"

real_call = stock_tools.call_tool


def fixture_call(name, args):
    if name == "get_earnings_calendar":
        return real_call(name, args)
    ticker = args.get("ticker", "全市场")
    text = (f"{ticker} 测试报价 $123.45" if name == "get_quote" else
            f"{ticker} 测试营收 100 亿美元" if name == "get_financials" else
            "20-F 是外国私人发行人的年度报告。离线测试样例。")
    return {"tool": name, "args": args, "ok": True, "source": "offline UI fixture",
            "as_of": date.today().isoformat(), "data": {}, "text": text, "note": "测试样例"}


def fixture_day(day):
    return ([{"symbol": "AAPL", "name": "Apple fixture", "time": "time-after-hours"},
             {"symbol": "MSFT", "name": "Microsoft fixture", "time": "time-after-hours"}]
            if day.day == 21 else [], True)


agent.call = fixture_call
agent.llm_client.is_available = lambda: model_config.public_status()["configured"]
agent.llm_client.chat_tools = lambda *a, **k: {"role": "assistant", "content": "离线模型测试回答：先明确目标，再安排任务。"}
agent.llm_client.test_connection = lambda config: (
    {"ok": True, "model": config["model"], "tool_calling": True, "elapsed_ms": 5}
    if config["api_key"] == "fixture-key" else {"ok": False, "error": "API Key 无效（离线测试）"})
stock_tools.search_symbols = lambda *a, **k: {"data": {"results": []}}
stock_tools._calendar_day_result = fixture_day


@app.before_request
def omit_unrelated_network_calls():
    if request.path.startswith("/api/") and request.path not in ("/api/ask", "/api/market", "/api/model"):
        return jsonify({"error": "Unrelated panel omitted in offline UI test", "ok": False,
                        "rows": [], "results": [], "ticks": []})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5174, threaded=True, use_reloader=False)
