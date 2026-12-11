"""灰度线上查询与回滚。"""
from domain.inputs import fail, integer, one, rows, text
from domain.search import query_generation


def open_route(conn, body, role):
    route = text(body, 'route')
    live_generation = text(body, 'live_generation')
    gray_generation = text(body, 'gray_generation')
    percent = integer(body, 'percent', 0,100)
    salt = text(body, 'salt')
    for key in (live_generation,gray_generation):
        if one(conn,'SELECT state FROM generations WHERE generation=?',(key,))['state']!='ready':
            fail('Publication needs a ready index generation',code='not_ready')

    row_id = conn.execute(
        'INSERT INTO routes (route, live_generation, gray_generation, percent, salt) VALUES (?, ?, ?, ?, ?)',
        (route, live_generation, gray_generation, percent, salt,),
    ).lastrowid

    recorded = one(
        conn,
        'SELECT route, live_generation, gray_generation, percent, salt FROM routes WHERE rowid=?',
        (row_id,),
    )
    return {**dict(recorded), 'row_id': row_id}



def route_record(conn, body, role):
    route = text(body, 'route')
    item = one(
        conn,
        'SELECT * FROM routes WHERE route=?',
        (route,),
        'Unknown routes reference',
    )

    return {
        **dict(item),
        'found': True,
    }



def gray_sets(conn, body, role):
    live_generation = text(body, 'live_generation')

    data = rows(
        conn,
        'SELECT route,gray_generation,percent FROM routes WHERE live_generation=? ORDER BY route  LIMIT 100',
        (live_generation,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def rollout_levels(conn, body, role):

    data = rows(
        conn,
        'SELECT percent,count(*) AS routes FROM routes GROUP BY percent ORDER BY percent  LIMIT 100',
        (),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def full_gray(conn, body, role):

    data = rows(
        conn,
        'SELECT route,gray_generation FROM routes WHERE percent=100 ORDER BY route  LIMIT 100',
        (),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def production_index(conn, body, role):

    data = rows(
        conn,
        "SELECT route,live_generation,revision FROM routes WHERE state='active' ORDER BY route  LIMIT 100",
        (),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def generation_bindings(conn, body, role):
    route = text(body, 'route')

    data = rows(
        conn,
        'SELECT r.route,g.generation,g.through FROM routes r JOIN generations g ON r.gray_generation=g.generation WHERE r.route=? ORDER BY route  LIMIT 100',
        (route,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



from hashlib import sha256
from domain.generation import tokenize


def shift_traffic(conn,body,role):
    route=route_record(conn,body,role)
    if route['revision']!=integer(body,'revision',1):
        fail('Read the current search routing state',code='route_revision')
    live=text(body,'live_generation');gray=text(body,'gray_generation');percent=integer(body,'percent',0,100)
    for key in (live,gray):
        if one(conn,'SELECT state FROM generations WHERE generation=?',(key,))['state']!='ready':
            fail('Search route references a retired generation',code='not_ready')
    conn.execute('UPDATE routes SET live_generation=?,gray_generation=?,percent=?,revision=revision+1 WHERE route=?',(live,gray,percent,route['route']))
    return route_record(conn,body,role)


def _session_key(body):
    for key in ("session", "session_id", "rehearsal", "rehearsal_id",
                "rehearsal_session", "show", "show_id", "slot", "slot_id",
                "program_session", "场号", "场次"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def search_reports(conn,body,role):
    query = text(body,'query')
    words = tokenize(query)
    session_key = _session_key(body)
    if session_key is not None:
        # 场号粘滞路由：同一排练的任一台琴谱架都读排练单上钉住的版次，
        # 与 visitor/stand 哈希桶和后续切流无关。
        from domain.rehearsal import search_by_session
        return search_by_session(conn, body, session_key, words)

    route=route_record(conn,body,role); visitor=text(body,'visitor')
    bucket=int.from_bytes(sha256((route['salt']+':'+visitor).encode()).digest()[:4],'big')%100
    generation=route['gray_generation'] if bucket<route['percent'] else route['live_generation']
    if route['state']!='active' or not words:
        return {'generation':generation,'documents':[],'reason':'not_searchable'}
    documents=query_generation(conn,generation,words)
    return {'generation':generation,'documents':documents,'reason':'matched' if documents else 'no_current_report'}
