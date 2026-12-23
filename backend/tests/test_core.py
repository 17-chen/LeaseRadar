from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import pytest
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from fastapi.testclient import TestClient
from app.domain import normalize_price, match
from app.collectors import nongjy_parse, nongjy_discover, validate_url, SourceError
from app.db import Session, User, Listing, Version, Outbox, Event, Subscription
from app.service import ingest, deliver_local
from app.main import app

def sample(price='120000.00'):
    return f'''<html><div><div class="cont-info-left-title">合成样例：测试路11号商铺五年租赁权</div>
    <div><span class="cont-info-left-bt">项目位置：</span><span>测试市测试区测试路11号</span></div>
    <div><span class="cont-info-left-bt">交易单位：</span>约60㎡</div>
    <div>起始价<span class="cont-info-left-timebox-price">{price}</span>元</div>
    <div class="signupButton">报名交保证金</div>
    报名截止时间：2099-10-16 16:00:00 竞价截止时间：2099-10-18 10:00:00</div></html>'''

def test_price_period_unknown_is_not_five_year_total():
    f, _, _ = nongjy_parse(sample(), 'https://www.nongjy.cn/web/propertyBid/detail/1')
    assert normalize_price(f)['first_year_monthly'] is None

def test_invalid_nongjy_deadline_keeps_other_fields_and_raw_evidence():
    html = sample().replace('2099-10-16 16:00:00', '2099-02-30 16:00:00')
    fields, evidence, _ = nongjy_parse(html, 'https://www.nongjy.cn/web/propertyBid/detail/1')
    assert fields['registration_deadline'] is None
    assert fields['auction_deadline'] == '2099-10-18T10:00:00+08:00'
    assert fields['title'] == '合成样例：测试路11号商铺五年租赁权'
    assert evidence['registration_deadline'] == '报名截止时间：2099-02-30 16:00:00'
    assert any('报名截止时间无效' in warning for warning in fields['warnings'])

def test_decimal_price_and_area():
    p = normalize_price({'raw_amount':'120000', 'area_m2':'60', 'period_basis':'first_year'})
    assert p['first_year_monthly'] == '10000.00'
    assert p['unit_monthly'] == '166.67'
    assert p['cost_complete'] is False

def test_normalized_prices_round_half_up_at_cent_boundaries():
    monthly = normalize_price({'raw_amount': '1.005', 'period_basis': 'monthly'})
    assert monthly['first_year_monthly'] == '1.01'
    per_area = normalize_price({'raw_amount': '2.01', 'area_m2': '2', 'period_basis': 'monthly'})
    assert per_area['unit_monthly'] == '1.01'

def test_malformed_grouping_does_not_change_price_or_area():
    valid = normalize_price({'raw_amount': '1,234.50', 'area_m2': '1,000', 'period_basis': 'monthly'})
    assert valid['first_year_monthly'] == '1234.50'
    assert valid['unit_monthly'] == '1.23'
    ambiguous_price = normalize_price({'raw_amount': '1,2', 'period_basis': 'monthly'})
    assert ambiguous_price['normalization_status'] == 'unknown'
    ambiguous_area = normalize_price({'raw_amount': '120', 'area_m2': '1,2', 'period_basis': 'monthly'})
    assert ambiguous_area['first_year_monthly'] == '120.00'
    assert ambiguous_area['unit_monthly'] is None

def test_extreme_numeric_inputs_remain_unknown_instead_of_crashing():
    oversized = normalize_price({'raw_amount': '1e1000', 'period_basis': 'monthly'})
    assert oversized['normalization_status'] == 'unknown'
    assert oversized['first_year_monthly'] is None
    tiny_area = normalize_price({'raw_amount': '100', 'area_m2': '1e-1000', 'period_basis': 'monthly'})
    assert tiny_area['first_year_monthly'] == '100.00'
    assert tiny_area['unit_monthly'] is None

@pytest.mark.parametrize('area', ['30', '100'])
def test_inclusive_bounds(area):
    assert match({'area_m2':area}, {'area_m2_min':'30', 'area_m2_max':'100'})['verdict']=='pass'

def test_unknown_use_never_passes_coffee():
    assert match({'operation':None}, {'operation':'coffee_beverage'})['verdict']=='unknown'

def test_keyword_ignores_surrounding_spaces_and_letter_case():
    fields = {'title': 'LeaseRadar 合成商铺', 'address': 'Test Road 11'}
    assert match(fields, {'keyword': ' leaseradar '})['checks']['keyword'] == 'pass'
    assert match(fields, {'keyword': ' test road '})['checks']['keyword'] == 'pass'
    assert match(fields, {'keyword': '  '})['verdict'] == 'pass'
    assert match(fields, {'keyword': 'missing'})['checks']['keyword'] == 'fail'

def test_registration_not_auction():
    fields={'registration_deadline':'2026-10-16T16:00:00+08:00','auction_deadline':'2026-10-18T10:00:00+08:00'}
    assert match(fields, {'registration_open':True}, datetime(2026,10,17,tzinfo=timezone.utc))['verdict']=='fail'

def test_abnormal_empty_list_fails():
    with pytest.raises(SourceError): nongjy_discover('<html>Maintenance</html>')

def test_nongjy_zero_page_total_cannot_report_coverage():
    html = '<a href="/web/propertyBid/detail/1">合成公告</a><span>1 / 0 页</span>'
    with pytest.raises(SourceError, match='页码与总数不一致'):
        nongjy_discover(html)

def test_nongjy_page_beyond_reported_total_cannot_report_coverage():
    html = '<a href="/web/propertyBid/detail/1">合成公告</a><span>3 / 2 页</span>'
    with pytest.raises(SourceError, match='页码与总数不一致'):
        nongjy_discover(html, page=3)

def test_nongjy_stale_page_cannot_report_requested_page_coverage():
    html = '<a href="/web/propertyBid/detail/1">合成公告</a><span>1 / 2 页</span>'
    with pytest.raises(SourceError, match='页码与总数不一致'):
        nongjy_discover(html, page=2)

@pytest.mark.parametrize('url', ['https://127.0.0.1/', 'http://www.nongjy.cn/', 'https://www.nongjy.cn.evil.test/', 'https://user@www.nongjy.cn/', 'https://www.nongjy.cn:8080/', 'https://www.nongjy.cn:bad/', 'https://[::1/'])
def test_ssrf_rejects_url(url):
    with pytest.raises(SourceError): validate_url(url)

@pytest.mark.parametrize('dns_error,retryable', [("EAI_AGAIN", True), ("EAI_NONAME", False)])
def test_source_dns_failure_retry_policy(monkeypatch, dns_error, retryable):
    import socket
    import app.collectors as collectors
    def unavailable(*args, **kwargs):
        raise socket.gaierror(getattr(socket, dns_error), 'synthetic DNS failure')
    monkeypatch.setattr(collectors.socket, 'getaddrinfo', unavailable)
    with pytest.raises(SourceError, match='DNS解析失败') as error:
        validate_url('https://www.nongjy.cn/web/propertyBid/detail/1')
    assert error.value.retryable is retryable


@pytest.mark.parametrize('content_type,accepted', [
    ('text/html; charset=utf-8', True),
    ('Text/Html', True),
    ('text/htmlx', False),
    ('application/text/html', False),
    ('application/json; note=text/html', False),
])
def test_fetch_requires_html_media_type(monkeypatch, content_type, accepted):
    from contextlib import contextmanager
    import httpx
    import app.collectors as collectors

    @contextmanager
    def response_for(_url):
        yield httpx.Response(200, headers={'content-type': content_type}, content=b'<html>ok</html>')

    monkeypatch.setattr(collectors, 'stream_public', response_for)
    if accepted:
        assert collectors.fetch('https://www.nongjy.cn/test') == '<html>ok</html>'
    else:
        with pytest.raises(SourceError, match='非HTML响应'):
            collectors.fetch('https://www.nongjy.cn/test')


def test_fetch_decodes_declared_chinese_charset(monkeypatch):
    from contextlib import contextmanager
    import httpx
    import app.collectors as collectors

    @contextmanager
    def response_for(_url):
        yield httpx.Response(200, headers={'content-type': 'text/html; charset=gbk'},
                             content='<html>招租公告</html>'.encode('gbk'))

    monkeypatch.setattr(collectors, 'stream_public', response_for)
    assert collectors.fetch('https://www.nongjy.cn/test') == '<html>招租公告</html>'


def test_fetch_rejects_oversized_declared_page_before_reading(monkeypatch):
    from contextlib import contextmanager
    import app.collectors as collectors

    class OversizedResponse:
        status_code = 200
        headers = {'content-type': 'text/html', 'content-length': '9' * 10000}

        def iter_bytes(self):
            pytest.fail('Oversized response body must not be read')

    @contextmanager
    def response_for(_url):
        yield OversizedResponse()

    monkeypatch.setattr(collectors, 'stream_public', response_for)
    with pytest.raises(SourceError, match='页面超过2MB限制'):
        collectors.fetch('https://www.nongjy.cn/test')


def test_fetch_bounds_streamed_page_without_declared_length(monkeypatch):
    from contextlib import contextmanager
    import app.collectors as collectors

    class StreamedResponse:
        status_code = 200
        headers = {'content-type': 'text/html'}

        def iter_bytes(self):
            yield b'x' * 2_000_001

    @contextmanager
    def response_for(_url):
        yield StreamedResponse()

    monkeypatch.setattr(collectors, 'stream_public', response_for)
    with pytest.raises(SourceError, match='页面超过2MB限制'):
        collectors.fetch('https://www.nongjy.cn/test')


@pytest.mark.parametrize('during_stream', [False, True])
def test_fetch_transport_failure_is_retryable_and_redacted(monkeypatch, during_stream):
    from contextlib import contextmanager
    import httpx
    import app.collectors as collectors

    class InterruptedResponse:
        status_code = 200
        headers = {'content-type': 'text/html'}

        def iter_bytes(self):
            raise httpx.ReadTimeout('synthetic-private-url-token')

    @contextmanager
    def response_for(_url):
        if not during_stream:
            raise httpx.ConnectError('synthetic-private-url-token')
        yield InterruptedResponse()

    monkeypatch.setattr(collectors, 'stream_public', response_for)
    with pytest.raises(SourceError) as error:
        collectors.fetch('https://www.nongjy.cn/test')
    assert error.value.retryable is True
    assert str(error.value) == '来源连接失败，请稍后重试'
    assert 'synthetic-private-url-token' not in str(error.value)


def test_crawl_does_not_store_transport_error_details(monkeypatch):
    from contextlib import contextmanager
    import httpx
    import app.collectors as collectors
    from app.db import Source, CrawlRun
    from app.service import crawl

    @contextmanager
    def failed_connection(_url):
        raise httpx.ConnectError('synthetic-private-url-token')
        yield

    monkeypatch.setattr(collectors, 'stream_public', failed_connection)
    with pytest.raises(SourceError, match='来源连接失败，请稍后重试'):
        crawl('nongjy', delay=0)

    with Session() as db:
        source = db.get(Source, 'nongjy')
        run = db.scalar(select(CrawlRun))
        assert source.status == 'degraded'
        assert source.error == run.error == '来源连接失败，请稍后重试'
        assert run.state == 'failed'


def test_repeat_crawl_and_notification_idempotency():
    with Session() as db:
        u=db.scalar(select(User).where(User.username=='member'))
        db.add(Subscription(user_id=u.id,name='all',filters={},unknown_policy='review_digest'));db.commit()
        for _ in range(2): ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample());db.commit()
        assert db.scalar(select(func.count()).select_from(Listing))==1
        assert db.scalar(select(func.count()).select_from(Version))==1
        assert db.scalar(select(func.count()).select_from(Outbox))==1
        row=db.scalar(select(Outbox));assert row.payload['match']['verdict']=='pass'
        db.add(Outbox(subscription_id=row.subscription_id,event_id=row.event_id,payload={}))
        with pytest.raises(IntegrityError): db.commit()
        db.rollback()
    deliver_local();deliver_local()
    with Session() as db: assert db.scalar(select(Outbox)).state=='accepted'

def test_price_reverts_to_earlier_value_keeps_new_version():
    with Session() as db:
        for amount in ['120000','100000','120000']:
            ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample(amount));db.commit()
        assert db.scalar(select(func.count()).select_from(Version))==3

def client_for(name):
    c=TestClient(app)
    r=c.post('/api/v1/auth/login',json={'username':name,'password':'test-password-123'})
    assert r.status_code==200
    c.headers['X-CSRF-Token']=r.json()['csrf'];return c

def test_permissions_csrf_and_session():
    c=client_for('member')
    assert c.patch('/api/v1/sources/nongjy',json={'enabled':True}).status_code==403
    c.headers.pop('X-CSRF-Token')
    assert c.post('/api/v1/subscriptions',json={'name':'x','filters':{}}).status_code==403
    assert TestClient(app).get('/api/v1/listings/1').status_code==401

def test_subscription_user_isolation_and_baseline():
    with Session() as db:
        ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample());db.commit()
    c=client_for('member');r=c.post('/api/v1/subscriptions',json={'name':'my filter','filters':{'area_m2_min':'30'}})
    assert r.status_code==200 and r.json()['baseline']['pass']==1
    with Session() as db: assert db.scalar(select(func.count()).select_from(Outbox))==0
    other=client_for('other');assert other.get('/api/v1/subscriptions').json()==[]
    assert other.patch('/api/v1/subscriptions/'+str(r.json()['id']),json={'name':'stolen','filters':{}}).status_code==404

def test_filter_validation_and_safe_detail():
    c=client_for('member')
    assert c.post('/api/v1/listings/search',json={'filters':{'area_m2_min':100,'area_m2_max':30}}).status_code==422
    with Session() as db:
        ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample());db.commit()
    detail=c.get('/api/v1/listings/1');assert detail.status_code==200
    assert detail.json()['evidence'] and detail.json()['first_year_monthly'] is None

def test_docx_lot_identity_and_price_conflict():
    from app.attachments import enrich_tables
    tables=[[['标的编号','标的概况','首年租金起始价'],['1','测试路11号商铺','120000元'],['2','测试路111号商铺','10000元']]]
    f={'title':'标的1：测试路11号商铺','raw_amount':'120000','warnings':[]};e={}
    assert enrich_tables(f,e,tables,'https://www.nongjy.cn/file.docx')
    assert f['period_basis']=='first_year' and '行2' in e['period_basis']
    f={'title':'测试路111号商铺','raw_amount':'120000','warnings':[]}
    assert not enrich_tables(f,{},tables,'https://www.nongjy.cn/file.docx')
    assert 'period_basis' not in f

def test_docx_rejects_entity_or_nonzip():
    from app.attachments import docx_tables
    with pytest.raises(SourceError): docx_tables(b'<html>error</html>')

def test_historical_disclosure_not_recommended():
    assert match({'disclosure_deadline':'2025-07-23'}, {'registration_open':True})['verdict']=='fail'

def test_comparison_missing_price_and_csv_injection():
    c=client_for('member')
    with Session() as db:
        ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample());db.commit()
        ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/2',sample().replace('合成样例：','=HYPERLINK '));db.commit()
    r=c.post('/api/v1/comparisons',json={'listing_ids':[1,2]})
    assert r.status_code==200 and all(x['first_year_monthly'] is None for x in r.json()['items'])
    assert "'=HYPERLINK" in c.get('/api/v1/exports/listings.csv').text

def test_durable_job_recovery_and_failure(monkeypatch):
    from app.db import Job
    from app.service import enqueue, poll_jobs
    import app.service as service
    with Session() as db:
        jid=enqueue(db,'nongjy'); assert enqueue(db,'nongjy')==jid;db.commit()
        job=db.get(Job,jid);job.state='running';job.lease_until='2000-01-01T00:00:00+00:00';db.commit()
    monkeypatch.setattr(service,'crawl',lambda sid: {'records':2})
    poll_jobs()
    with Session() as db:
        assert db.get(Job,jid).state=='complete'
        assert db.get(Job,jid).result['records']==2
        second=enqueue(db,'nongjy');db.commit()
    def fail(sid): raise SourceError('HTTP 403')
    monkeypatch.setattr(service,'crawl',fail);poll_jobs()
    with Session() as db: assert db.get(Job,second).state=='failed'

def test_sold_price_kind_does_not_become_starting_bid():
    f,_,_=nongjy_parse(sample().replace('起始价','成交价'),'https://www.nongjy.cn/web/propertyBid/detail/1')
    assert f['price_kind']=='sale'

def test_sort_tolerates_unknown_price_kind():
    with Session() as db:
        for i, html in enumerate([sample(), sample().replace('起始价','未声明金额性质')], 1):
            ingest(db,'nongjy',f'https://www.nongjy.cn/web/propertyBid/detail/{i}',html);db.commit()
    c=client_for('member')
    r=c.post('/api/v1/listings/search',json={'sort':'monthly'})
    assert r.status_code==200 and r.json()['total']==2
    assert {x['price_kind'] for x in r.json()['items']} == {'starting_bid', None}

def test_same_input_new_extraction_is_not_market_change(monkeypatch):
    import app.service as service
    with Session() as db:
        ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample());db.commit()
    parser=service.PARSERS['nongjy']
    def corrected(html,url):
        fields,evidence,text=parser(html,url)
        fields['area_m2']='61'
        return fields,evidence,text
    monkeypatch.setitem(service.PARSERS,'nongjy',corrected)
    with Session() as db:
        ingest(db,'nongjy','https://www.nongjy.cn/web/propertyBid/detail/1',sample());db.commit()
        events=list(db.scalars(select(Event).order_by(Event.id)))
        assert [e.kind for e in events]==['new','reprocessing']

def test_retry_wait_honors_server_delay_and_stops_after_three(monkeypatch):
    import app.service as service
    from app.db import Job, Source
    from datetime import datetime, timezone
    with Session() as db:
        jid=service.enqueue(db,'nongjy');db.commit()
    calls=[]
    def limited(sid):
        calls.append(sid)
        raise SourceError('HTTP 429', retryable=True, retry_after=600)
    monkeypatch.setattr(service,'crawl',limited)
    service.poll_jobs();service.poll_jobs()
    assert len(calls)==1
    with Session() as db:
        job=db.get(Job,jid)
        assert job.state=='retry_wait' and job.attempts==1
        assert (datetime.fromisoformat(job.retry_at)-datetime.now(timezone.utc)).total_seconds()>590
    for _ in range(2):
        with Session() as db:
            db.get(Job,jid).retry_at='2000-01-01T00:00:00+00:00';db.commit()
        service.poll_jobs()
    with Session() as db:
        assert db.get(Job,jid).state=='failed' and db.get(Job,jid).attempts==3
        assert not db.get(Source,'nongjy').enabled

def test_retry_after_http_date_and_blocked_status():
    import httpx
    from app.collectors import response_error
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone
    future=format_datetime(datetime.now(timezone.utc)+timedelta(minutes=5))
    assert response_error(httpx.Response(503,headers={'Retry-After':future})).retry_after>290
    assert response_error(httpx.Response(429,headers={'Retry-After':'garbage'})).retry_after is None
    assert response_error(httpx.Response(403)).blocked
    assert not response_error(httpx.Response(403)).retryable

def test_excessive_retry_after_requires_review_instead_of_overflowing_scheduler():
    import httpx
    from app.collectors import response_error
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone
    later = format_datetime(datetime.now(timezone.utc) + timedelta(days=31))
    for value in ('999999999999999999999999', later):
        error = response_error(httpx.Response(429, headers={'Retry-After': value}))
        assert not error.retryable
        assert error.retry_after > 30 * 86400
    assert response_error(httpx.Response(429, headers={'Retry-After': str(30 * 86400)})).retryable

def test_backfill_cursor_only_advances_after_complete_page(monkeypatch):
    import app.service as service
    from app.db import Source
    urls=[]
    def fake_fetch(url):
        urls.append(url)
        if 'pageNum=2' in url: raise SourceError('temporary',retryable=True)
        return 'list'
    monkeypatch.setattr(service,'fetch',fake_fetch)
    monkeypatch.setitem(service.DISCOVERERS,'nongjy',lambda html,page: ([f'https://www.nongjy.cn/web/propertyBid/detail/{page}'],3))
    monkeypatch.setattr(service,'ingest',lambda *args,**kwargs: (1,False))
    with pytest.raises(SourceError): service.crawl('nongjy',pages=2,delay=0,backfill=True)
    with Session() as db:
        assert db.get(Source,'nongjy').backfill_page==2
        assert db.get(Source,'nongjy').lease_until is None
    monkeypatch.setattr(service,'fetch',lambda url: 'list')
    result=service.crawl('nongjy',pages=2,delay=0,backfill=True)
    assert result['start_page']==2 and result['pages']==2
    with Session() as db: assert db.get(Source,'nongjy').backfill_page==1

def test_source_api_supports_backfill_and_exposes_progress():
    c=client_for('admin')
    assert c.post('/api/v1/sources/nongjy/runs?kind=invalid').status_code==422
    jid=c.post('/api/v1/sources/nongjy/runs?kind=backfill').json()['job_id']
    assert c.get(f'/api/v1/jobs/{jid}').json()['kind']=='backfill'
    assert c.get('/api/v1/sources').json()[0]['backfill_page']==1

def test_enabled_scheduler_alternates_front_details_and_backfill(monkeypatch):
    import app.service as service
    from app.db import Source, Job
    calls=[]
    monkeypatch.setattr(service,'crawl',lambda sid,**kwargs: calls.append(kwargs.get('backfill',False)) or {'records':0})
    with Session() as db:
        db.get(Source,'nongjy').enabled=True;db.commit()
    service.poll_jobs(); service.poll_jobs(); service.poll_jobs()
    assert calls==[False, True]
    with Session() as db:
        assert [j.kind for j in db.scalars(select(Job).order_by(Job.id))]==['front','details','backfill']
