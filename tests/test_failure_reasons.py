import pytest
from sovoice.media_workflow import _public_worker_failure_message

@pytest.mark.parametrize('code,raw,expected', [
 ('download_failed', 'timed out', '媒体下载超时，请稍后重试'),
 ('download_failed', 'HTTP Error 503', '媒体平台暂不可用，请稍后重试'),
 ('download_failed', 'Sign in to confirm your age', '媒体需要登录或访问权限'),
 ('asr_failed', 'ASR quality failed', '转写结果未通过质量检查'),
 ('analysis_failed', 'HTTP Error 503', '摘要服务暂不可用，请稍后重试'),
 ('download_failed', 'Requested format is not available', '媒体音频格式暂不可用'),
 ('download_failed', 'HTTP Error 403: Forbidden', '媒体平台限制访问，请稍后重试'),
 ('download_failed', 'HTTP Error 412: Precondition Failed', '媒体平台限制访问，请稍后重试'),
 ('download_failed', 'Unable to extract initial state', '媒体页面解析失败'),
 ('download_failed', 'could not find chrome cookies database', '无法读取浏览器登录信息'),
 ('analysis_failed', 'request timed out', '摘要服务请求超时'),
 ('analysis_failed', 'analysis provider returned an empty response', '摘要服务返回空结果'),
 ('analysis_failed', 'HTTP Error 401: Unauthorized', '摘要服务认证失败，请检查服务配置'),
])
def test_failure_reason_is_safe_and_idempotent(code, raw, expected):
    raw += ' https://private.example/?token=test-secret /private/workspace/file'
    assert _public_worker_failure_message(code, raw) == expected
    assert _public_worker_failure_message(code, expected) == expected

def test_unknown_failure_does_not_expose_raw_details():
    result = _public_worker_failure_message('analysis_failed', 'test-secret /private/workspace/file')
    assert result == '摘要服务出错'


def test_download_reason_persists_without_private_exception(tmp_path):
    from sovoice.media_workflow import MediaStore
    store = MediaStore(tmp_path)
    store.register_worker('worker', ['transcribe'], software_version='test', model_revisions={'transcribe':'test'}, slots={'transcribe':1})
    media, _, _ = store.get_or_create_transcribe_target('https://youtu.be/public-video')
    lease = store.claim_work('worker')
    store.fail_transcribe('worker', lease['lease_id'], error_code='download_failed', message='HTTP Error 403: Forbidden test-secret /private/workspace/file', retryable=True)
    reopened = MediaStore(tmp_path).media_detail(media['media_id'])
    stage = next(s for s in reopened['stages'] if s['kind'] == 'transcribe')
    assert stage['error_code'] == 'download_failed'
    assert stage['error_message'] == '媒体平台限制访问，请稍后重试'
    assert 'test-secret' not in str(reopened)


def test_terminal_download_error_takes_precedence_over_earlier_attempt():
    assert _public_worker_failure_message('download_failed', 'Requested format is not available\n\nHTTP Error 403: Forbidden') == '媒体平台限制访问，请稍后重试'


def test_failed_retranscription_keeps_verified_transcript_readable(tmp_path):
    from sovoice.client_gateway import media_list_item
    from sovoice.media_workflow import MediaStore
    store = MediaStore(tmp_path)
    store.register_worker('worker', ['transcribe'], software_version='test', model_revisions={'transcribe':'test'}, slots={'transcribe':1})
    media, _, _ = store.get_or_create_transcribe_target('https://youtu.be/readable-retry')
    mid = media['media_id']
    lease = store.claim_work('worker')
    store.complete_transcribe('worker', lease['lease_id'], 'Original text.', '1\n00:00:00,000 --> 00:00:02,000\nOriginal text.\n', media_duration_seconds=2)
    store.retry_media(mid, resolution={'force_local_asr': True})
    lease = store.claim_work('worker')
    store.fail_transcribe('worker', lease['lease_id'], error_code='download_failed', message='HTTP Error 503', retryable=True)
    reopened = MediaStore(tmp_path).media_detail(mid)['media']
    assert reopened['inbox_status'] == 'readable'
    assert reopened['target_statuses']['transcribe'] == 'failed'
    assert reopened['retry_available']
    assert reopened['completed_at'] is None
    assert store.read_artifact(mid, 'main_transcript')[1].decode() == 'Original text.'
    client = media_list_item(reopened)
    assert client['state'] == 'readable'
    assert 'transcript' in client['available_results']
