"""Public API contract, no requests: failures must not publish empty success."""
from types import SimpleNamespace
import pytest
import smart_money as sm

WALLET='0x'+'a'*40

def page(row):return {'data':[row],'pagination':{'limit':50,'offset':0,'has_more':False}}

def serve(monkeypatch,body=None,error=None):
    calls=[]
    def get(url,**kwargs):
        calls.append((url,kwargs))
        if error:raise error
        payload=body(kwargs['params']) if callable(body) else body
        return SimpleNamespace(raise_for_status=lambda:None,json=lambda:payload)
    class Client:
        def __init__(self,**kwargs):pass
        def __enter__(self):return SimpleNamespace(get=get)
        def __exit__(self,*args):pass
    monkeypatch.setattr(sm.httpx,'Client',Client)
    return calls

def position(**updates):
    row=dict(slug='fixture',title='Fixture?',outcome='No',avg_price=.3,current_price=.4,
        current_size=1000,current_value=400,status='OPEN',proxy_wallet=WALLET,
        condition_id='condition',token_id='selected-no',outcome_index=1,
        opposite_outcome='Yes',opposite_token_id='other-yes')
    row.update(updates);return row

def test_leaderboard_uses_v2_envelope_and_deduplicates_wallets(monkeypatch):
    body=page(dict(user_id=WALLET));body['data'].append(dict(user_id=WALLET.upper()))
    calls=serve(monkeypatch,body)
    assert sm._fetch_leaderboard(limit=100)==[WALLET]
    assert calls[0][0].endswith('/v2/leaderboard')
    assert calls[0][1]['params']==dict(time_period='week',sort_by='PNL',limit=50,category='overall')

def test_positions_preserve_selected_token_and_real_economics(monkeypatch):
    calls=serve(monkeypatch,page(position()))
    values=sm._fetch_trader_positions(WALLET)
    assert len(values)==1 and values[0].outcome=='No'
    assert values[0].current_value==400 and values[0].avg_price==.3
    assert values[0].condition_id=='condition' and values[0].outcome_id=='selected-no'
    assert calls[0][0].endswith('/v2/positions')
    assert calls[0][1]['params']['status']=='OPEN'
    assert 'sizeThreshold' not in calls[0][1]['params']

@pytest.mark.parametrize('updates',[{'outcome':None},{'outcome':'Team B'},{'token_id':None},
    {'status':'REDEEMABLE'},{'proxy_wallet':'different'},{'current_value':float('nan')},
    {'avg_price':None},{'current_size':1},{'outcome_index':999}])
def test_missing_unsupported_or_inconsistent_rows_are_not_coerced(monkeypatch,updates):
    serve(monkeypatch,page(position(**updates)))
    assert sm._fetch_trader_positions(WALLET)==[]

@pytest.mark.parametrize('body',[[],{}, {'data':None,'pagination':{}}, {'data':[],'pagination':None}])
def test_invalid_envelopes_are_unavailable_not_empty_success(monkeypatch,body):
    serve(monkeypatch,body)
    with pytest.raises(RuntimeError):sm._fetch_leaderboard()
    with pytest.raises(RuntimeError):sm._fetch_trader_positions(WALLET)

def test_failed_request_aborts_the_cohort(monkeypatch):
    calls=serve(monkeypatch,error=sm.httpx.ConnectError('fixture'))
    with pytest.raises(RuntimeError):sm.build_smart_money_signals()
    assert len(calls)==1

def test_successful_empty_page_remains_empty(monkeypatch):
    serve(monkeypatch,{'data':[],'pagination':{'limit':50,'offset':0,'has_more':False}})
    assert sm._fetch_leaderboard()==[]
    assert sm._fetch_trader_positions(WALLET)==[]


@pytest.mark.parametrize('pagination',[{}, {'limit':50,'offset':0,'has_more':1},
    {'limit':True,'offset':0,'has_more':False}, {'limit':50,'offset':-1,'has_more':False}])
def test_malformed_pagination_is_not_complete_empty(monkeypatch,pagination):
    serve(monkeypatch,{'data':[],'pagination':pagination})
    with pytest.raises(RuntimeError):sm._fetch_leaderboard()
    with pytest.raises(RuntimeError):sm._fetch_trader_positions(WALLET)


def test_truncated_wallet_page_cannot_publish_no_signals(monkeypatch):
    body=page(position(status='REDEEMABLE'));body['pagination']['has_more']=True
    calls=serve(monkeypatch,body)
    monkeypatch.setattr(sm,'_fetch_leaderboard',lambda **kw:[WALLET])
    with pytest.raises(RuntimeError,match='incomplete'):
        sm.build_smart_money_signals(top_n_traders=1)
    assert len(calls)==1  # bounded request; no hidden/unbounded fanout


def test_wallet_cursor_keeps_anchor_and_value_filter_and_reads_short_pages(monkeypatch):
    first=page(position())
    first['pagination'].update(has_more=True,next_cursor='second')
    last=page(position(condition_id='another',token_id='another-no'))
    last['pagination'].update(offset=1,next_cursor=None)
    calls=serve(monkeypatch,lambda params:last if 'cursor' in params else first)

    assert [row.outcome_id for row in sm._fetch_trader_positions(WALLET)]==['selected-no','another-no']
    initial,continuation=(call[1]['params'] for call in calls)
    assert initial['user']==WALLET and 'offset' not in continuation
    assert initial['filter_type']=='CASH' and initial['filter_amount']==200
    assert continuation==dict(initial,cursor='second')


def test_small_value_threshold_retains_the_original_token_floor(monkeypatch):
    calls=serve(monkeypatch,page(position()))
    sm._fetch_trader_positions(WALLET,min_value=.03)
    params=calls[0][1]['params']
    assert params['filter_type']=='TOKENS' and params['filter_amount']==.01


def test_repeat_cursor_aborts_without_returning_partial_wallet(monkeypatch):
    first=page(position())
    first['pagination'].update(has_more=True,next_cursor='second')
    again=page(position(condition_id='another',token_id='another-no'))
    again['pagination'].update(offset=1,has_more=True,next_cursor='second')
    calls=serve(monkeypatch,lambda params:again if 'cursor' in params else first)
    with pytest.raises(RuntimeError,match='repeated cursor'):
        sm._fetch_trader_positions(WALLET)
    assert len(calls)==2


def test_repeated_position_cannot_double_the_wallet_weight(monkeypatch):
    first=page(position())
    first['pagination'].update(has_more=True,next_cursor='second')
    last=page(position(current_value=450,current_size=1125))
    last['pagination'].update(offset=1,next_cursor=None)
    serve(monkeypatch,lambda params:last if 'cursor' in params else first)
    with pytest.raises(RuntimeError,match='duplicate position'):
        sm._fetch_trader_positions(WALLET)


def test_position_page_budget_refuses_partial_wallet(monkeypatch):
    monkeypatch.setattr(sm,'_MAX_POSITION_PAGES',1)
    first=page(position())
    first['pagination'].update(has_more=True,next_cursor='second')
    calls=serve(monkeypatch,first)
    with pytest.raises(RuntimeError,match='incomplete'):
        sm._fetch_trader_positions(WALLET)
    assert len(calls)==1


@pytest.mark.parametrize('updates',[{'condition_id':' '},{'token_id':' '},{'slug':' '},
    {'outcome_index':2},{'outcome_index':True},{'opposite_outcome':'Team B'},
    {'opposite_outcome':'No'},{'opposite_token_id':'selected-no'},
    {'opposite_token_id':None}])
def test_incoherent_binary_identity_is_excluded(monkeypatch,updates):
    serve(monkeypatch,page(position(**updates)))
    assert sm._fetch_trader_positions(WALLET)==[]
