"""Offline Chinese-reading UI fixture; isolated keys and translation cache."""
import json
from pathlib import Path

import global_ask_fixture as fixture
from flask import jsonify, request
from core import diff_reader, diff_zh, model_config

app = fixture.app
app.before_request_funcs[None].remove(fixture.omit_unrelated_network_calls)
diff_reader.CACHE_DIR = Path(fixture.fixture_config.name) / 'translations'
OLD = 'Further, our investments in publicly traded companies could create volatility in our results and may generate losses up to the value of the investment.'
NEW = 'These investments may generate realized and unrealized gains or losses and we could realize losses up to the value of the investments.'


def translate_mock(messages):
    rows = json.loads(messages[-1]['content'])
    return {'content': json.dumps({'translations': [
        {'index': row['index'], 'text': '交付可能延迟至2027年。'} for row in rows]}, ensure_ascii=False)}


diff_reader.llm_client._chat = translate_mock


@app.before_request
def offline_panels():
    # 测试要能重复跑：上一轮点过「生成完整中文译文」会写进缓存，
    # 再跑时那一条已经有了译文、不再显示「主题提示」，断言就会假红。
    if request.path == '/api/__reset':
        for cached in diff_reader.CACHE_DIR.glob('*.json'):
            cached.unlink(missing_ok=True)
        # 模型配置也要清：上一轮存过 key 之后，「未配置模型」那条断言就不成立了
        model_config.CONFIG_PATH.unlink(missing_ok=True)
        return jsonify({'ok': True})
    if request.path == '/api/diff':
        filing = {'form': '10-K', 'period': '2026-01-01', 'filing_date': '2026-02-01'}
        return jsonify(diff_reader.enrich({
            'ticker': 'NVDA', 'filing_old': filing, 'filing_new': filing,
            'stats': {'added': 1, 'removed': 1, 'modified': 1, 'unchanged': 0,
                      'old_total': 2, 'new_total': 2},
            'modified': [{'old_text': OLD, 'new_text': NEW, 'similarity': .38,
                          'preview_old': OLD, 'preview_new': NEW, **diff_zh.explain(OLD, NEW)}],
            'added': ['Delivery may be delayed until 2027.'], 'removed': [OLD]}))
    if request.path.startswith('/api/') and request.path not in (
            '/api/model', '/api/diff/translate', '/api/market', '/api/ask'):
        return jsonify({'error': 'Unrelated offline panel', 'rows': [], 'ticks': [], 'results': []})


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5174, threaded=True, use_reloader=False)
