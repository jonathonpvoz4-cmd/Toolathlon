import asyncio
import ast
import importlib.util
import json
from pathlib import Path
import runpy
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.task_retry import deferred_retry_reason, has_terminal_result


@pytest.fixture
def stock():
    path = Path(__file__).resolve().parents[1] / 'tasks/finalpool/stock-build-position/evaluation/main.py'
    spec = importlib.util.spec_from_file_location('stock_evaluation', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('locks', [0, 1, 3, 4])
def test_cache_lock_gets_three_retries(stock, monkeypatch, locks):
    history = Mock(empty=False)
    history.__getitem__ = Mock(return_value=SimpleNamespace(iloc=[123.0]))
    history_call = Mock(side_effect=[sqlite3.OperationalError('database is locked')] * locks + [history])
    monkeypatch.setattr(stock.yf, 'Ticker', Mock(return_value=SimpleNamespace(history=history_call)))
    sleep = Mock()
    monkeypatch.setattr(stock.time, 'sleep', sleep)
    if locks == 4:
        with pytest.raises(stock.StockPriceDatabaseLocked, match='MSFT: database is locked'):
            stock.get_stock_price_sync('MSFT')
    else:
        assert stock.get_stock_price_sync('MSFT') == {
            'ticker': 'MSFT', 'open_price': 123.0, 'success': True,
        }
    assert history_call.call_count == min(locks + 1, 4)
    assert [call.args[0] for call in sleep.call_args_list] == list(range(1, min(locks, 3) + 1))


def test_other_price_errors_are_not_retried(stock, monkeypatch):
    history = Mock(side_effect=ValueError('unrelated price error'))
    monkeypatch.setattr(stock.yf, 'Ticker', Mock(return_value=SimpleNamespace(history=history)))
    assert stock.get_stock_price_sync('MSFT')['error'] == 'unrelated price error'
    assert history.call_count == 1


def test_exhausted_cache_lock_emits_retryable_evaluation_exit(stock, monkeypatch, capsys):
    def fail_main(coroutine):
        error_class = coroutine.cr_frame.f_globals['StockPriceDatabaseLocked']
        coroutine.close()
        raise error_class('MSFT: database is locked')

    monkeypatch.setattr(stock.asyncio, 'run', fail_main)
    monkeypatch.setattr(sys, 'argv', ['grade'])
    with pytest.raises(SystemExit) as error:
        runpy.run_path(stock.__file__, run_name='__main__')
    assert error.value.code == 75
    assert capsys.readouterr().err == 'EVALUATION_RETRYABLE_ERROR: MSFT: database is locked\n'


@pytest.mark.asyncio
async def test_stock_and_exchange_rate_queries_are_serial(stock, monkeypatch):
    active = 0
    peak = 0
    calls = []

    async def fetch(function, ticker):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append(ticker)
        await asyncio.sleep(0)
        active -= 1
        return ticker

    monkeypatch.setattr(stock.asyncio, 'to_thread', fetch)
    tickers = ['MSFT', '0700.HK', 'HKDUSD=X', 'CNYUSD=X']
    assert await stock.get_stock_prices_async(tickers) == tickers
    assert calls == tickers
    assert peak == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(('code', 'error', 'passed'), [
    (75, 'EVALUATION_RETRYABLE_ERROR: MSFT: database is locked\n', None),
    (1, 'EVALUATION_RETRYABLE_ERROR: text alone is insufficient\n', False),
    (75, 'unrelated evaluator failure', False),
    (0, '', True),
])
async def test_scoring_failure_enters_existing_retry_only_with_explicit_signal(
    tmp_path, code, error, passed,
):
    source = Path(__file__).resolve().parents[1] / 'utils/evaluation/evaluator.py'
    tree = ast.parse(source.read_text())
    method = next(node for node in next(node for node in tree.body if isinstance(node, ast.ClassDef)
                                      and node.name == 'TaskEvaluator').body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == 'evaluate_one')
    method.decorator_list = []
    namespace = {'Dict': dict, 'Any': object, 'TRUSTED_RESOLVED_CONFIG_MARKER': object(),
                 'TaskStatus': SimpleNamespace(SUCCESS=SimpleNamespace(value='success'))}
    namespace['TaskConfig'] = SimpleNamespace(from_dict=Mock(return_value=SimpleNamespace(
        log_file='trace.json', agent_workspace='workspace', launch_time='now',
        evaluation=SimpleNamespace(groundtruth_workspace='truth', evaluation_command='grade'),
    )))
    namespace['run_command'] = AsyncMock(return_value=('grade output', error, code))
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), 'exec'), namespace)
    score = await namespace['evaluate_one']({
        'config': {}, 'status': 'success',
    })
    assert score['pass'] is passed
    (tmp_path / 'status.json').write_text(json.dumps({
        'preprocess': 'done', 'running': 'done', 'evaluation': passed,
    }))
    (tmp_path / 'eval_res.json').write_text(json.dumps(score))
    assert has_terminal_result(tmp_path, retry_exhausted=True) is (passed is not None)
    assert deferred_retry_reason(tmp_path) == (
        'environment_or_evaluation_incomplete' if passed is None else None
    )
