"""额度只表示周期内比例；未知数据退回本协作工作量，绝不推算套餐容量。"""
from __future__ import annotations

import hashlib
import json
import math
import queue
import time


TOTAL_POLICY='equal-total-v2'


def initialize_totals(db):
    # 只在新协作创建时调用。旧 turn_usage 要求 task_id 非空，不能表示独立协调消息。
    db.execute("""CREATE TABLE workload_turns(
        thread_id TEXT NOT NULL,turn_id TEXT NOT NULL,member TEXT NOT NULL,
        binding_version INTEGER NOT NULL,task_id TEXT REFERENCES tasks(id),
        kind TEXT NOT NULL,tokens INTEGER NOT NULL,PRIMARY KEY(thread_id,turn_id))""")
    db.execute('CREATE INDEX workload_task_binding ON messages(task_id,kind,recipient,recipient_version)')
    db.execute("INSERT INTO pair_settings VALUES('load_policy',?)",(json.dumps(TOTAL_POLICY),))


def sample(params):
    if not isinstance(params,dict):return None
    thread,turn=params.get('threadId'),params.get('turnId')
    usage=params.get('tokenUsage')
    last=usage.get('last') if isinstance(usage,dict) else None
    tokens=last.get('totalTokens') if isinstance(last,dict) else None
    if (not all(isinstance(v,str) and v.strip() for v in (thread,turn))
            or type(tokens) is not int or not 0<=tokens<2**63):return None
    return thread,turn,tokens


def record(db,bound,task_id,kind,reading):
    thread,turn,tokens=reading
    # 两个观察入口可能收到同一回合，重复采样只更新原归属的读数。
    return bool(db.execute("""INSERT INTO workload_turns VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(thread_id,turn_id) DO UPDATE SET tokens=excluded.tokens
        WHERE member=excluded.member AND binding_version=excluded.binding_version
        AND task_id IS excluded.task_id AND kind=excluded.kind""",
        (thread,turn,bound['id'],bound['binding_version'],task_id,kind,tokens)).rowcount)


def review_sample(client,thread,turn):
    """独占审核客户端的信号队列，仅读取当前审核回合，忽略累计值和其他会话。"""
    signals=getattr(client,'signal_events',None)
    if not isinstance(signals,(queue.Queue,queue.SimpleQueue)):return None
    latest=None
    for _ in range(2048):
        try:event=signals.get_nowait()
        except queue.Empty:break
        if not isinstance(event,dict) or event.get('method')!='thread/tokenUsage/updated':continue
        reading=sample(event.get('params'))
        if reading and reading[:2]==(thread,turn):latest=reading
    return latest


def total_loads(db):
    members={r['id']:r for r in db.execute('SELECT id,binding_version,lifecycle FROM members')}
    observed=dict.fromkeys(members,0)
    estimates=dict.fromkeys(members,0)
    measured=set()
    turns=positive=task_tokens=0
    for row in db.execute("""SELECT w.* FROM workload_turns w JOIN members m
            ON m.id=w.member AND m.binding_version=w.binding_version"""):
        turns+=1
        tokens=row['tokens']
        if not tokens:continue
        positive+=1
        observed[row['member']]+=tokens
        if row['kind']=='task':
            task_tokens+=tokens
            measured.add((row['member'],row['task_id']))
    effort=0
    # 已退出成员的旧任务不转嫁给同席位继任者。未派发的固定任务预留一次。
    for task in db.execute("""SELECT t.id,t.assignee,t.effort,t.status FROM tasks t
            JOIN members m ON m.id=t.assignee
            WHERE (t.status<>'pending' OR t.assignment_mode='fixed')
            AND (t.status='pending' OR NOT EXISTS (
                SELECT 1 FROM messages x WHERE x.task_id=t.id AND x.kind='task' AND x.recipient=t.assignee
                AND x.recipient_version<>m.binding_version))"""):
        owner=task['assignee']
        if (owner,task['id']) in measured:effort+=task['effort']
        elif task['status']!='cancelled':estimates[owner]+=task['effort']
    # 结果、问答和审核只增加各自负担，不替代原任务估算。
    unit=task_tokens/effort if effort else (sum(observed.values())/positive if positive else None)
    loads={m:estimates[m]+(observed[m]/unit if unit else 0) for m in members}
    active=[m for m,r in members.items() if r['lifecycle']!='retired']
    return {'load_policy':TOTAL_POLICY,'loads':loads,'observed_tokens':observed,
            'estimated_effort':estimates,'usage_turns':turns,'tokens_per_effort':unit,
            'calibration':'task' if effort else ('turn_fallback' if positive else 'effort_only'),
            'soft_target':{m:1/len(active) for m in active}}


def snapshot(payload, *, model=None, limit_id=None, account=None, now=None):
    now=time.time() if now is None else now
    result={'observed_at':now,'model':model,'pool':account,'reliability':'missing',
            'remaining':None,'windows':[],'limit_id':None}
    buckets=payload.get('rateLimitsByLimitId')
    if isinstance(buckets,dict) and buckets:
        key=limit_id or (model if model in buckets else None)
        if key is None and len(buckets)==1:key=next(iter(buckets))
        if key not in buckets:
            result['reliability']='bucket_unknown';return result
        bucket=buckets[key]
    else:bucket=payload.get('rateLimits')
    if not isinstance(bucket,dict):return result
    result['limit_id']=bucket.get('limitId') or (key if buckets else 'legacy')
    for name in ('primary','secondary'):
        window=bucket.get(name)
        if window is None:continue
        if not isinstance(window,dict):return result
        used,duration,reset=(window.get(k) for k in ('usedPercent','windowDurationMins','resetsAt'))
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in (used,duration,reset)):
            return result
        if not 0<=used<=100 or duration<=0:return result
        result['windows'].append({'remaining':100-used,'duration_mins':duration,'resets_at':reset})
    if not result['windows']:return result
    result['remaining']=min(w['remaining'] for w in result['windows'])
    result['reliability']='reset_pending' if any(w['resets_at']<=now for w in result['windows']) else 'fresh'
    return result


def current(data, now=None):
    value=dict(data)
    now=time.time() if now is None else now
    value['age_seconds']=max(0,now-value.get('observed_at',0))
    if value.get('reliability')=='fresh':
        if value['age_seconds']>120:value['reliability']='stale'
        elif any(w['resets_at']<=now for w in value.get('windows',[])):value['reliability']='reset_pending'
    return value


def pool_key(account, home):
    # 身份仅用于本地资源池去重，不保存邮箱或认证响应。
    identity=account.get('account') or {}
    key=identity.get('accountId') or identity.get('id') or identity.get('email')
    return hashlib.sha256(str(key or home).lower().encode('utf-8')).hexdigest()


def plan_work(data):
    """对未派发的候选项分批。依赖必须在前一批或更早完成。"""
    try:
        from .pair_core import identifier, normalize_scopes, scopes_overlap
    except ImportError:
        from pair_core import identifier, normalize_scopes, scopes_overlap
    if not isinstance(data, dict) or set(data) - {'units','seats'}:
        raise ValueError('仅接受 units 和 seats')
    units, seats = data.get('units'), data.get('seats', 2)
    if type(seats) is not int or not 2 <= seats <= 4 or not isinstance(units,list) or not 1 <= len(units) <= 128:
        raise ValueError('须提供 1–128 个候选项和 2–4 个席位')
    work = {}
    for item in units:
        if not isinstance(item,dict) or set(item) - {'id','effort','allow','resources','depends_on'}:
            raise ValueError('候选项字段不合法')
        key = identifier(item.get('id'))
        effort = item.get('effort')
        if key in work or type(effort) is not int or effort not in (1,2,3,5,8):
            raise ValueError('标识重复或工作量不合法')
        for field in ('allow','resources','depends_on'):
            values = item.get(field,[])
            if not isinstance(values,list) or not all(isinstance(v,str) and v.strip() for v in values):
                raise ValueError('范围、资源和依赖须为非空字符串列表')
        work[key] = (effort, normalize_scopes(item.get('allow',[])),
                     {r.strip().casefold() for r in item.get('resources',[])}, set(item.get('depends_on',[])))
    if any(deps - work.keys() for _,_,_,deps in work.values()):
        raise ValueError('存在未声明的依赖项')
    total = sum(row[0] for row in work.values())
    pending, batches = set(work), []
    while pending:
        ready = [k for k in pending if not work[k][3] & pending]
        if not ready:
            raise ValueError('候选项存在循环依赖')
        batch = []
        for key in sorted(ready, key=lambda k:(-work[k][0],k)):
            _,paths,resources,_ = work[key]
            if any(resources & work[k][2] or scopes_overlap(paths,work[k][1]) for k in batch):
                continue
            batch.append(key)
            if total < 5 or len(batch) == seats:
                break
        pending.difference_update(batch)
        batches.append(batch)
    parallel = any(len(batch)>1 for batch in batches)
    return {'advisory_only':True, 'total_effort':total, 'batches':batches,
            'recommendation':'parallel' if parallel else 'single_owner',
            'reason':'small_scope' if total<5 else ('independent_work' if parallel else 'serial_constraints')}


def choose(candidates, effort, quotas, loads):
    if not candidates:return None,'no_safe_member'
    eligible=[m for m in candidates if not (quotas[m].get('reliability')=='fresh' and quotas[m].get('remaining')==0)]
    if not eligible:return None,'quota_exhausted'
    if len(eligible)==1:return eligible[0],'only_safe_member'
    comparable=[]
    for index,a in enumerate(eligible):
        for b in eligible[index+1:]:
            qa,qb=quotas[a],quotas[b]
            if (qa.get('reliability')==qb.get('reliability')=='fresh'
                    and qa.get('pool')!=qb.get('pool') and qa.get('limit_id')==qb.get('limit_id')
                    and sorted(w['duration_mins'] for w in qa['windows'])==sorted(w['duration_mins'] for w in qb['windows'])):
                comparable.append((a,b))
    if effort>=5 and comparable:
        a,b=max(comparable,key=lambda p:abs(quotas[p[0]]['remaining']-quotas[p[1]]['remaining']))
        if abs(quotas[a]['remaining']-quotas[b]['remaining'])>=20:
            return (a if quotas[a]['remaining']>quotas[b]['remaining'] else b),'quota_gap_at_least_20pp'
    selected=min(eligible,key=lambda m:(loads.get(m,0),m))
    return selected,('workload_balance' if comparable else 'workload_fallback')


def loads(db):
    return summary(db)['loads']


def summary(db):
    policy=db.execute("SELECT value FROM pair_settings WHERE key='load_policy'").fetchone()
    if policy and json.loads(policy[0])==TOTAL_POLICY:return total_loads(db)
    burden=legacy_loads(db)
    share=.30 if len(burden)<=2 else (.15 if len(burden)==3 else .10)
    return {'loads':burden,'soft_target':{'A':share,'others':1-share},
            'usage_turns':db.execute('SELECT count(*) FROM turn_usage').fetchone()[0]}


def legacy_loads(db):
    rows=list(db.execute('SELECT member,task_id,sum(tokens) FROM turn_usage GROUP BY member,task_id'))
    # 同一协作中有实测的任务才参与校准；未经观测的任务继续使用 effort。
    measured={task:tokens for _,task,tokens in rows}
    efforts={r['id']:r['effort'] for r in db.execute('SELECT id,effort FROM tasks')}
    units=sum(measured.values())/sum(efforts[t] for t in measured) if measured and sum(measured.values()) else None
    result={r[0]:0.0 for r in db.execute('SELECT id FROM members')}
    for task in db.execute("SELECT id,assignee,effort FROM tasks WHERE status<>'pending' OR assignment_mode='fixed'"):
        result[task['assignee']]+=measured[task['id']]/units if units and task['id'] in measured else task['effort']
    return result
