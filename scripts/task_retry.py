"""One additional task execution after exhausted model API request retries."""
import json
from pathlib import Path
import re


def retry_marker(directory):
    directory = Path(directory)
    return directory.parent/'.api-retries'/(directory.name+'.json')


def can_retry_api_failure(directory):
    directory = Path(directory)
    if (directory/'fatal_model_api.json').exists():
        return False
    if retry_marker(directory).exists():
        return False
    try:
        status = json.loads((directory/'status.json').read_text())
        score = json.loads((directory/'eval_res.json').read_text())
        if status.get('preprocess') != 'done' or status.get('running') != 'fail' or score.get('pass', False) is not None:
            return False
        return bool(re.search(
            r'^Error when running agent - Failed to get response after \d+ retries, error:',
            (directory/'run.log').read_text(errors='replace'), re.M))
    except (OSError, ValueError, AttributeError):
        return False


def claim_api_retry(directory):
    marker = retry_marker(directory)
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open('x') as stream:
        json.dump({'additional_attempts': 1, 'reason': 'model_api_retries_exhausted'}, stream)
