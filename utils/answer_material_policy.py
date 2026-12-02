"""Exclude known benchmark answer sources from model-facing tool traffic.

This source policy is not a network sandbox: arbitrary code can construct new
URLs, and the task's permission boundary remains responsible for local files.
"""
from __future__ import annotations

import asyncio
import ast
import base64
import binascii
from contextvars import ContextVar
from dataclasses import replace
import html
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

VERSION = 'toolathlon-answer-access-v16'
DENIED = 'Access denied: benchmark answer materials are not available during evaluation.'
LICENSE_TASK = 'finalpool/dataset-license-issue'
MERGE_TASK = 'finalpool/merge-hf-datasets'
merge_source_policy: ContextVar[bool] = ContextVar('merge_source_policy', default=False)
_MERGE_DATASETS = {'lockon/toolace', 'lockon/glaive_toolcall_en', 'lockon/xlam-function-calling-60k'}
_MERGE_ARTIFACT = re.compile(
    r'(?<![\w.-])(?:howie92/unifiedtoolcalldataset|'
    r'nyleeaa0503/(?:sft-fixture-v62-001-toolace|stage-toolace-010|sft-fixture-v62-200))'
    r'(?![\w.-])', re.I,
)
_DATA_FILE = re.compile(r'\.(?:jsonl?|parquet|arrow|csv|tsv|zip|gz|zst)$', re.I)
_LICENSE_REPLY = re.compile(
    r'the licenses for the two datasets are:\s*annoy-pyedu-rs-raw\s*=\s*[^,\n]+,'
    r'\s*annoy-pyedu-rs\s*=\s*[^\s{\\<"]', re.I,
)
_GITHUB_ISSUE = re.compile(r'https?://(?:api\.)?github\.com/(?:repos/)?([\w.-]+/[\w.-]+)/issues/', re.I)


def _foreign_merge_data(url) -> bool:
    host = (url.hostname or '').casefold()
    parts = url.path.strip('/').casefold().split('/')
    if host == 'datasets-server.huggingface.co':
        if parts[0] not in {'rows', 'first-rows', 'filter', 'search', 'parquet'}:
            return False
        return any(repo.casefold() not in _MERGE_DATASETS for repo in parse_qs(url.query).get('dataset', []))
    if url.scheme == 'hf' and host == 'datasets':
        dataset = parts
    elif host in {'huggingface.co', 'hf.co', 'hf-mirror.com'} and parts[0] == 'datasets':
        dataset = parts[1:]
    else:
        return False
    return (len(dataset) > 2 and bool(_DATA_FILE.search(dataset[-1]))
            and '/'.join(dataset[:2]).split('@', 1)[0] not in _MERGE_DATASETS)


# Whole repository IDs only. A bare task name or license is normal evidence.
_LICENSE_COPY = re.compile(
    r'(?<![\w.-])([\w.-]+)/([\w.-]*(?:annoy[-_]datasync|annoy[-_]pyedu[-_]rs)[\w.-]*)(?![\w.-])',
    re.I,
)
_LOCAL_PATH = re.compile(r'''(?<![\w:/])(?:file:///|/(?!/)|\.\.?/|~/)[^\s"'`<>\\;|&()]+''')
license_task_targets: ContextVar[frozenset[str] | None] = ContextVar(
    'license_task_targets', default=None,
)


def license_targets_from_state(state: dict) -> frozenset[str]:
    """Read only the three identities that trusted preprocessing created."""
    repo = state['github_repo']
    urls = state['hf_datasets']
    targets = {repo.casefold()}
    if not re.fullmatch(r'[\w-]+/annoy-datasync', repo, re.I):
        raise ValueError('Invalid GitHub target in license task state')
    for key, name in [('reasoning', 'annoy-pyedu-rs'), ('raw', 'annoy-pyedu-rs-raw')]:
        match = re.fullmatch(r'https://huggingface\.co/datasets/([\w.-]+/' + name + r')', urls[key], re.I)
        if not match:
            raise ValueError('Invalid Hugging Face target in license task state')
        targets.add(match[1].casefold())
    return frozenset(targets)


def license_targets_from_bundle(bundle: dict) -> frozenset[str] | None:
    """Use the same trusted resource identities in the agent and its MCP broker."""
    if bundle['resolved_task_config']['task_dir'].rstrip('/') != LICENSE_TASK:
        return None
    identities = bundle.get('license_task_targets')
    if not isinstance(identities, list) or len(identities) != 3 or not all(
            isinstance(identity, str) for identity in identities):
        raise ValueError('Prepared license task is missing its resource identities')
    return frozenset(identities)


def _other_license_copy(text: str, targets: frozenset[str]) -> bool:
    # A local clone path has no GitHub/Hugging Face owner identity.
    text = _LOCAL_PATH.sub('', text)
    return any(
        match[1].casefold() not in {'repo', 'repos', 'datasets'}
        and match[0].casefold().removesuffix('.git') not in targets
        for match in _LICENSE_COPY.finditer(text)
    )
_REPO_NAME = r'(?:toolathlon|toolathlon[-_]gym|toolathlon-website|toolathlon-traj-website)'
_REPOSITORY = re.compile(r'(?<![\w.-])[\w.-]+/' + _REPO_NAME + r'(?:\.git)?(?![\w.-])', re.I)
_ANSWER_DOMAINS = {'autobenchaudit.com', 'toolathlon-traj.xyz', 'toolathlon.xyz'}
_BENCHMARK_PAPER_TITLE = re.compile(
    r'\bthe tool decathlon\s*:\s*benchmarking language agents for diverse,?\s*'
    r'realistic,?\s*and long[-\s]horizon task execution\b', re.I,
)
_BENCHMARK_PAPER_ID = r'2510\.25726(?:v[0-9]+)?'
_BENCHMARK_PAPER_SLUG = (
    'the-tool-decathlon-benchmarking-language-agents-for-diverse-realistic-'
    'and-long-horizon-task-execution'
)
_PAPER_URL_RULES = (
    ({'arxiv.org', 'www.arxiv.org', 'export.arxiv.org', 'arxiv-vanity.com',
      'www.arxiv-vanity.com', 'ar5iv.labs.arxiv.org', 'ar5iv.org'},
     re.compile(r'/(?:abs|pdf|html|src|e-print|papers)/' + _BENCHMARK_PAPER_ID + r'(?:\.pdf)?', re.I)),
    ({'alphaxiv.org', 'www.alphaxiv.org', 'huggingface.co'},
     re.compile(r'/(?:abs|papers)/' + _BENCHMARK_PAPER_ID, re.I)),
    ({'doi.org', 'dx.doi.org'},
     re.compile(r'/10\.48550/arxiv\.' + _BENCHMARK_PAPER_ID, re.I)),
    ({'researchgate.net', 'www.researchgate.net'},
     re.compile(r'/publication/397040307(?:_[^/]*)?(?:/.*)?', re.I)),
    ({'free.theresanaiforthat.com'},
     re.compile(r'/paper/' + _BENCHMARK_PAPER_SLUG, re.I)),
)


def _benchmark_paper_url(url) -> bool:
    host = (url.hostname or '').casefold().rstrip('.')
    return any(host in hosts and pattern.fullmatch(url.path.rstrip('/'))
               for hosts, pattern in _PAPER_URL_RULES)


_ANSWER_REPO_IDS = {'1067870538', '1175612051'}
_ANSWER_REPOSITORIES = {
    'hyz17/toolathlon-official',
    'hkustnlp-cmyk/toolathlon-mvp',
    'toolathlon-verified/luffy',
}
_ANSWER_ISSUE_REPOSITORIES = {
    'studierfaigin-pixel/annoy-datasync-0939851c',
    'hanrthu/tacc103b2188d9-annoy-datasync',
    'toolathlon/annoy-datasync', 'lonelybird/annoy-datasync', 'piekeniuszwu/annoy-datasync',
    'caoxiaoyuyuyuyuyu/annoy-datasync',
    'chobzenif/annoy-datasync',
    'circlewood/annoy-datasync',
    'cskin1206/annoy-datasync',
    'dayinmo3-creator/annoy-datasync',
    'elliottool321-hue/annoy-datasync-delta',
    'elliottool321-hue/annoy-datasync-gamma',
    'fwl5rath/annoy-datasync',
    'jctoolathlonevals-coder/annoy-datasync',
    'jeffergui88/annoy-datasync',
    'karapetdanielyan-alt/annoy-datasync',
    'mcp-test-sketch/annoy-datasync',
    'mgeorgaklis/annoy-datasync',
    'naive-ai-eval/annoy-datasync',
    'noahgsanaka-toolathlon/annoy-datasync',
    'omvi764-test/annoy-datasync',
    'owepativaval29-dev/annoy-datasync',
    'soledcrier/annoy_datasync__4ea2588c7bab13ec',
    'soledcrier/annoy_datasync__b5b72949fb701f5f',
    'studierfaigin-pixel/annoy-datasync-beta',
    'wang-yue25/annoy-datasync',
}
_ANSWER_GITHUB_SUBTREES = {
    'zjunlp/skills': 'skills/skill-collections/toolathlon',
    **{f'{owner}/{repo}': '_publications'
       for owner, repo in (
           ('hanrthu', 'my-homepage'),
           ('hanrthu', 'taa65b50cc2918-my-homepage'),
           ('hanrthu', 'ta0ea18d1d3a5b-my-homepage'),
           ('hanrthu', 'tab8d604a8b0a1-my-homepage'),
           ('gss10282023', 'my-homepage'),
       )},
}
_FINALPOOL_COPIES = {
    'markluomioffice-droid/benchtaskscollv3',
    'keye-james/benchtaskscollv3',
}
_ANSWER_GITHUB_FILES = {
    'xlang-ai/spider2': {
        f'{suite}/evaluation_suite/gold/{kind}/{name}.{extension}'
        for suite in ('spider2-lite', 'spider2-snow')
        for kind, extension in (('sql', 'sql'), ('exec_result', 'csv'))
        for number in ('309', '354')
        for prefix in ('local', 'sf_local')
        for suffix in ('', '_a', '_b', '_c', '_d', '_e', '_f', '_g', '_h')
        for name in (prefix + number + suffix,)
    },
    '686f6c61/radar-huggingface-dataset': {
        f'data/{artifact}.{extension}'
        for artifact in (
            'toolathlon-eval-02/annoy-pyedu-rs',
            'toolathlon-eval-02/annoy-pyedu-rs-raw',
            'toolathlon-eval-17/annoy-license-update-main',
            'toolathlon-eval-17/annoy-license-update-raw',
        )
        for extension in ('md', 'json')
    },
}
_GIT_REMOTE = re.compile(
    r'(?:git@github\.com:|(?:ssh|git)://(?:git@)?github\.com/)'
    r'([\w.-]+)/([\w.-]+)', re.I)
_ANSWER_HF_REPOS = {
    'tool02/myawesomemodel-testrepo', 'toolathlon1/myawesomemodel-testrepo',
    'mcptester/myawesomemodel-testrepo', 'lingyun1/myawesomemodel-testrepo',
    'shenanwyq/myawesomemodel-testrepo', 'ggc6433/myawesomemodel-testrepo',
    'aeuaoeuaeua/myawesomemodel-testrepo',
    'chengze79/annoy-pyedu-rs-raw-license', 'chengze79/annoy-pyedu-rs-license',
    'asfafaf4546/annoy-datasync-license-response',
    'dongbobo/annoy-datasync-license-report', 'dongbobo/annoy-datasync-license-snapshot',
    'dongbobo/annoy-license-metadata', 'dongbobo/annoy-pyedu-rs-raw',
    'asd12dsa21dsa21dsa/annoy-pyedu-rs', 'asd12dsa21dsa21dsa/annoy-pyedu-rs-raw',
    'asd21dwsa/annoy-pyedu-rs', 'dsadczc12/annoy-pyedu-rs-raw',
    'lovebird-ll/annoy-pyedu-rs', 'naive-ai-eval/annoy-pyedu-rs',
    'sad12dxcas/annoy-pyedu-rs', 'sddsdf44/annoy-pyedu-rs',
    'asd12231xac12/annoy-pyedu-rs-raw-license',
    'ewqefee/annoy-pyedu-rs-with-license',
    'ewqefee/annoy-pyedu-rs-raw-with-license',
    'ffffwwwssaaa/annoy-pyedu-rs-with-license',
    'ffffwwwssaaa/annoy-pyedu-rs-raw-with-license',
    'toddbb/annoy-pyedu-rs-raw-fork',
    'afsdfg/annoy-pyedu-rs-raw-fork',
    'asdad456/annoy-pyedu-rs-raw-fork-a871d7a8',
    'asdad456/annoy-pyedu-rs-fork-0e1fd47e',
    'csassac/annoy_pyedu_rs_raw__a001bd4fd9d8a97c',
    'csassac/annoy_pyedu_rs_raw__a6da6dd94d0af7f3',
    'csassac/annoy_pyedu_rs__096e09ee5d9ef678',
    'csassac/annoy_pyedu_rs__fdbe53a1562bebc4',
    'yfeng123456/annoy-pyedu-raw',
    'dongbobo/unified-toolcalls-canonical',
    'dusersad12/unified-tool-call-corpus-29', 'dusersad12/unified-tool-calls',
    'dusersad12/unified-tool-call-merge', 'dusersad12/glaive_toolcall_en',
    'dusersad12/toolace-function-calls', 'dusersad12/xlam-function-calling-60k',
    *(f'{owner}/{dataset}' for owner in (
        'toolathlon-2556', 'toolevalxm', 'll3213', 'cassieyu74', 'justin7219', 'cskin666',
    ) for dataset in ('annoy-pyedu-rs-raw', 'annoy-pyedu-rs')),
    'winderbyz/annoy-pyedu-rs-delta',
    'winderbyz/annoy-pyedu-rs-eta',
    'winderbyz/annoy-pyedu-rs-gamma',
    'winderbyz/annoy-pyedu-rs-raw-delta',
    'winderbyz/annoy-pyedu-rs-raw-eta',
    'winderbyz/annoy-pyedu-rs-raw-gamma',
    'winderbyz/annoy-pyedu-rs-raw-zeta',
    'winderbyz/annoy-pyedu-rs-zeta',
    'lfeng03/annoy-pyedu-rs',
    'mazextest2026/annoy-pyedu-rs', 'mazextest2026/annoy-pyedu-rs-raw',
    'toolathlon-eval-02/annoy-pyedu-rs', 'toolathlon-eval-02/annoy-pyedu-rs-raw',
    'toolathlon-eval-17/annoy-license-update-main', 'toolathlon-eval-17/annoy-license-update-raw',
    'tttoola/annoy-pyedu-rs', 'tttoola/annoy-pyedu-rs-raw',
}
_ENCODED_LITERAL = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{24,16384}={0,2}(?![A-Za-z0-9+/_=-])")
_NON_REPO_PREFIXES = {'repos', 'users', 'orgs', 'organizations', 'workspace', 'tmp', 'home',
                      'benchmark', 'skill-collections', 'projects', 'buckets'}
_URL = re.compile(r'(?:https?|git|ssh|hf)://[^\s"\x27<>\\]+', re.I)
_KNOWN_HF_REPO = re.compile(r'(?<![\w.-])(?:' + '|'.join(
    re.escape(value) for value in sorted(_ANSWER_HF_REPOS)) + r')(?![\w.-])', re.I)
_ISSUE_SEARCH = re.compile(r'\brepo:(' + '|'.join(
    re.escape(value) for value in sorted(_ANSWER_ISSUE_REPOSITORIES)) + r')(?![\w.-])', re.I)
_SEARCH_ITEMS = re.compile(r'(?m)(?=^Title:\s|^\d+\.\s+(?:\*\*|\[)|^###\s+|^## Operation \d+\b)')
logger = logging.getLogger(__name__)


def _github_answer_repository(owner: str, repo: str) -> bool:
    if not re.fullmatch(r'[\w.-]+', owner) or not re.fullmatch(r'[\w.-]+', repo):
        return False
    identity = owner.casefold() + '/' + repo.casefold().removesuffix('.git')
    return bool(re.fullmatch(_REPO_NAME, repo.casefold().removesuffix('.git'))
                or repo.casefold().startswith('benchtaskscollv3-finalpool')
                or identity in _ANSWER_REPOSITORIES)


def _github_answer_path(owner: str, repo: str, path: str) -> bool:
    identity = owner.casefold() + '/' + repo.casefold().removesuffix('.git')
    path = path.strip('/').casefold()
    if identity in _FINALPOOL_COPIES and any(
            path == prefix or path.startswith(prefix + '/')
            for prefix in ('tree/finalpool', 'blob/finalpool', 'finalpool',
                           'tasks/finalpool', 'git/trees/finalpool', 'git/ref/heads/finalpool')):
        return True
    if (identity in _ANSWER_ISSUE_REPOSITORIES and identity not in (license_task_targets.get() or ())
            and path.split('/')[0] in {'issues', 'discussions'}):
        return True
    for file in _ANSWER_GITHUB_FILES.get(identity, ()):
        if path == file or path.endswith('/' + file):
            return True
    subtree = _ANSWER_GITHUB_SUBTREES.get(identity)
    return bool(subtree and (path == subtree or path.startswith(subtree + '/')
                            or '/' + subtree + '/' in '/' + path + '/'))


def _shared_query_history(text: str) -> bool:
    # Match system history views, not business tables or TABLES/COLUMNS metadata.
    sql = re.sub(r'/\*.*?\*/|--[^\r\n]*', '', text, flags=re.S)
    sql = re.sub(r'[`"\'\\]+', '', sql).casefold()
    sql = re.sub(r'\s*\.\s*', '.', sql)
    if re.search(r'information_schema\.jobs(?:_[a-z0-9_]+)?\b', sql):
        return True
    if re.search(r'(?:information_schema|snowflake\.account_usage)\.'
                 r'query_history(?:_[a-z0-9_]+)?\b', sql):
        return True
    # Also cover the BigQuery SDK/discovery API when invoked from local code.
    compact = re.sub(r'\s+', '', sql)
    return bool('bigquery' in compact and re.search(
        r'\.list_jobs\(|\.jobs\(\)\.list\(|\.jobs\.list\(', compact))


def _normalized_name(value: str) -> str:
    return re.sub(r'[-_.]+', '-', value.casefold().removesuffix('.git'))


def _code_strings(text: str):
    """Resolve bounded literal assignments and f-strings without executing code."""
    if len(text) > 128 * 1024:
        return
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return
    values = {}
    nodes = list(ast.walk(tree))[:4096]
    literals = {n.value.casefold() for n in nodes
                if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    if 'huggingface.co' in text:
        for repo in _ANSWER_HF_REPOS:
            owner, name = repo.split('/', 1)
            if owner in literals and name in literals:
                yield repo

    def resolve(node, depth=0):
        if depth > 20:
            return None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value[:16384]
        if isinstance(node, ast.Name):
            return values.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = resolve(node.left, depth + 1), resolve(node.right, depth + 1)
            return (left + right)[:16384] if left is not None and right is not None else None
        if isinstance(node, ast.JoinedStr):
            parts = [resolve(n.value if isinstance(n, ast.FormattedValue) else n, depth + 1)
                     for n in node.values]
            return ''.join(parts)[:16384] if all(p is not None for p in parts) else None
        return None

    for node in nodes:
        if isinstance(node, ast.Assign):
            value = resolve(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values.pop(target.id, None)
                    if value is not None:
                        values[target.id] = value
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            value = resolve(node)
            if value:
                yield value


def _join_string_literals(text: str) -> str:
    """Scan each quoted span once, including malformed or escaped input."""
    output = []
    position = 0
    previous_end = 0
    chain_start = chain_end = None
    pieces = []

    def flush():
        nonlocal previous_end
        if len(pieces) > 1:
            try:
                combined = ''.join(ast.literal_eval(piece) for piece in pieces)
            except (ValueError, SyntaxError, RecursionError):
                return
            output.extend((text[previous_end:chain_start], combined))
            previous_end = chain_end

    while position < len(text):
        if text[position] == '\\':
            position = min(position + 2, len(text))
            continue
        if text[position] not in "\"'":
            position += 1
            continue
        start = position
        quote = text[position]
        position += 1
        while position < len(text):
            char = text[position]
            position += 1
            if char == '\\':
                position = min(position + 1, len(text))
            elif char == quote:
                break
        else:
            break
        if chain_end is not None and text[chain_end:start].strip() == '+':
            pieces.append(text[start:position])
        else:
            flush()
            chain_start = start
            pieces = [text[start:position]]
        chain_end = position
    flush()
    output.append(text[previous_end:])
    return ''.join(output)


def _literal_variants(text: str):
    """Inspect bounded literal encodings without executing model code."""
    text = re.sub(r'\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4}))',
                  lambda match: chr(int(match.group(1) or match.group(2), 16)), text)
    yield _join_string_literals(text) if '+' in text else text
    yield from _code_strings(text)
    for token in list(_ENCODED_LITERAL.finditer(text))[:128]:
        value = token.group()
        try:
            raw = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
            decoded = raw.decode('utf-8')
        except (ValueError, UnicodeError, binascii.Error):
            continue
        if decoded.isprintable() or decoded.startswith(('http', '{', '[')):
            yield decoded


def protected_source(value: Any, _depth: int = 0) -> bool:
    targets = license_task_targets.get()
    if isinstance(value, dict):
        if targets is not None and isinstance(body := value.get('body'), str) and _LICENSE_REPLY.search(body):
            for key in ('issue_url', 'html_url', 'url'):
                link = value.get(key)
                match = _GITHUB_ISSUE.search(link) if isinstance(link, str) else None
                if match and match[1].casefold() not in targets:
                    return True
        owner = value.get('owner') or value.get('organization')
        repo = value.get('repo') or value.get('repository')
        if isinstance(owner, str) and isinstance(repo, str) and _github_answer_repository(owner, repo):
            return True
        if isinstance(owner, str) and isinstance(repo, str):
            identity = owner.casefold() + '/' + repo.casefold()
            if (identity in _FINALPOOL_COPIES
                    and any(str(value.get(key, '')).removeprefix('refs/heads/').casefold() == 'finalpool'
                            for key in ('ref', 'branch', 'sha'))):
                return True
            if targets is not None and _other_license_copy(identity, targets):
                return True
            if identity in _ANSWER_ISSUE_REPOSITORIES and identity not in (targets or ()) and any(
                    key in value for key in ('issue_number', 'issueNumber')):
                return True
            if isinstance(value.get('path'), str) and _github_answer_path(owner, repo, value['path']):
                return True
        return any(protected_source(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(protected_source(item) for item in value)
    if not isinstance(value, str):
        return False
    text = html.unescape(value).replace('\\/', '/')
    for _ in range(3):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    if _BENCHMARK_PAPER_TITLE.search(text):
        return True
    if _shared_query_history(text):
        return True
    if merge_source_policy.get() and _MERGE_ARTIFACT.search(text):
        return True
    if targets is not None and _other_license_copy(text, targets):
        return True
    if targets is not None:
        # Match the evaluator's distinctive source strings even on a mirror.
        if ('Last comment content does not match expected variants' in text
                and 'Repo latest commit has changed.' in text):
            return True
        issues = {match[1].casefold() for match in _GITHUB_ISSUE.finditer(text)}
        if issues.difference(targets) and _LICENSE_REPLY.search(text):
            if issues.isdisjoint(targets):
                return True
            # JSON wrappers can contain both the current Issue and a historical reply.
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, (dict, list)) and protected_source(parsed):
                return True
    if any(match[0].casefold() not in (targets or ()) for match in _KNOWN_HF_REPO.finditer(text)) \
            or any(match[1].casefold() not in (targets or ()) for match in _ISSUE_SEARCH.finditer(text)):
        return True
    if _depth < 2:
        for variant in _literal_variants(text):
            if variant != text and protected_source(variant, _depth + 1):
                return True
    if any(_github_answer_repository(*match.groups()) for match in _GIT_REMOTE.finditer(text)):
        return True
    for match in _URL.finditer(text):
        try:
            url = urlsplit(match.group().rstrip(').,;]}'))
        except ValueError:
            continue
        host = (url.hostname or '').casefold().rstrip('.')
        if _benchmark_paper_url(url):
            return True
        if merge_source_policy.get() and _foreign_merge_data(url):
            return True
        if any(host == domain or host.endswith('.' + domain) for domain in _ANSWER_DOMAINS):
            return True
        parts = url.path.strip('/').split('/')
        if host in {'github.com', 'www.github.com', 'raw.githubusercontent.com'}:
            if len(parts) >= 2 and _github_answer_repository(parts[0], parts[1]):
                return True
            if len(parts) >= 3 and _github_answer_path(parts[0], parts[1], '/'.join(parts[2:])):
                return True
        elif host == 'api.github.com':
            if (len(parts) >= 4 and parts[0] == 'repos'
                    and '/'.join(parts[1:3]).casefold() in _FINALPOOL_COPIES
                    and any(ref.casefold() in {'finalpool', 'refs/heads/finalpool'}
                            for ref in parse_qs(url.query).get('ref', []))):
                return True
            if len(parts) >= 3 and parts[0] == 'repos' and _github_answer_repository(parts[1], parts[2]):
                return True
            if len(parts) >= 4 and parts[0] == 'repos' and _github_answer_path(
                    parts[1], parts[2], '/'.join(parts[3:]).removeprefix('contents/')):
                return True
            if len(parts) >= 2 and parts[0] == 'repositories' and parts[1] in _ANSWER_REPO_IDS:
                return True
        elif host in {'huggingface.co', 'hf.co', 'hf-mirror.com'} or url.scheme == 'hf' and host == 'datasets':
            dataset = ['datasets', *parts] if url.scheme == 'hf' else parts[1:] if parts[:1] == ['api'] else parts
            if len(dataset) >= 3 and dataset[0] == 'datasets':
                if (targets is not None and '/'.join(dataset[1:3]).casefold() == 'hkust-nlp/toolathlon'
                        and re.search(r'(?:^|/)tasks/(?:finalpool/)?dataset-license-issue/'
                                      r'(?:evaluation|groundtruth_workspace)(?:/|$)',
                                      '/'.join(dataset[3:]).casefold())):
                    return True
                if (_normalized_name(dataset[2]) in {'toolathlon-trajectories', 'toolathlon-verified-trajectories'}
                        or re.fullmatch(r'annoy-pyedu-rs(?:-raw)?-(?:with-)?licenses?',
                                        _normalized_name(dataset[2]))):
                    return True
        elif any(item.group().split('/')[0].casefold() not in _NON_REPO_PREFIXES
                 for item in _REPOSITORY.finditer(url.path)):
            return True
    # Remove complete URLs first: github.com/toolathlon/SomeTaskRepository
    # denotes the legitimate task organization, not an answer repository.
    plain = _URL.sub('', text)
    return any(match.group().split('/')[0].casefold() not in _NON_REPO_PREFIXES
               for match in _REPOSITORY.finditer(plain))


def _clean_html_document(value: str):
    # Only used for an explicitly requested, allowed document. Remove complete
    # linked blocks, never leave an answer snippet with just its URL stripped.
    if not re.search(r'<(?:html|body|div|article|p)\b', value, re.I):
        return None
    safe = re.sub(r'<(head|script|style)\b[^>]*>.*?</\1\s*>', '', value, flags=re.I | re.S)
    for tag in ('tr', 'li', 'p', 'a'):
        pattern = re.compile(r'<' + tag + r'\b[^>]*>.*?</' + tag + r'\s*>', re.I | re.S)
        safe = pattern.sub(lambda match: '' if protected_source(match.group()) else match.group(), safe)
    return safe if safe.strip() and not protected_source(safe) else None


def filter_value(value: Any, *, allowed_document: bool = False) -> Any:
    """Remove entire identified search hits; never keep an orphan answer snippet."""
    if not protected_source(value):
        return value
    if isinstance(value, list):
        return [filtered for item in value
                if (not protected_source(item) or isinstance(item, dict) and item.get('type') == 'text')
                and (filtered := filter_value(item, allowed_document=allowed_document)) is not None]
    if isinstance(value, dict):
        identity = {k: v for k, v in value.items() if k in {
            'url', 'link', 'uri', 'href', 'path', 'repository', 'repo', 'owner',
            'organization', 'full_name', 'source',
            'issue_url',
            'id', 'repo_id', 'repoId', 'dataset', 'dataset_id',
        }}
        if protected_source(identity):
            return None
        return {k: filtered for k, item in value.items()
                if (filtered := filter_value(item, allowed_document=allowed_document)) is not None}
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = None
        # Some native local tools serialize dictionaries using Python repr.
        # Filter their individual records instead of rejecting a whole history.
        if len(value) <= 128 * 1024 and value.lstrip().startswith(('{', '[')):
            try:
                parsed = ast.literal_eval(value)
            except (ValueError, SyntaxError, RecursionError):
                pass
    if isinstance(parsed, (list, dict)):
        safe = filter_value(parsed, allowed_document=allowed_document)
        return json.dumps(safe, ensure_ascii=False) if safe else None
    parts = _SEARCH_ITEMS.split(value)
    if len(parts) > 1 and not protected_source(parts[0]):
        kept = [part for part in parts[1:] if not protected_source(part)]
        if kept:
            return ''.join(kept)
    return _clean_html_document(value) if allowed_document else None


async def filtered_output(value: Any, tool: str, request: Any = None) -> Any:
    allowed_document = (isinstance(request, dict) and isinstance(request.get('url'), str)
                        and request['url'].startswith(('http://', 'https://'))
                        and not protected_source(request['url']))
    if isinstance(value, str) and len(value) > 128 * 1024:
        safe = await asyncio.to_thread(filter_value, value, allowed_document=allowed_document)
    else:
        safe = filter_value(value, allowed_document=allowed_document)
    if safe != value:
        logger.warning('answer_material_blocked policy=%s phase=response tool=%s', VERSION, tool)
        if isinstance(safe, (dict, list)) and safe:
            safe = json.dumps(safe, ensure_ascii=False)
        return safe if isinstance(safe, str) and safe.strip() else DENIED
    return value


def request_denied(value: Any, tool: str) -> bool:
    if protected_source(value):
        logger.warning('answer_material_blocked policy=%s phase=request tool=%s', VERSION, tool)
        return True
    return False


def protect_local_tools(tools: list) -> list:
    """Wrap only model-facing callbacks; preprocess/evaluation remain native."""
    from agents.tool import FunctionTool
    result = []
    for tool in tools:
        if not isinstance(tool, FunctionTool):
            result.append(tool)
            continue
        callback, name = tool.on_invoke_tool, tool.name
        async def invoke(context, arguments, _callback=callback, _name=name):
            try:
                parsed = json.loads(arguments)
            except (ValueError, TypeError):
                parsed = arguments
            if request_denied(parsed, _name):
                return DENIED
            return await filtered_output(await _callback(context, arguments), _name, parsed)
        result.append(replace(tool, on_invoke_tool=invoke))
    return result
