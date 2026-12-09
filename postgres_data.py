"""Narrow PostgreSQL adapter for the application's existing table and RPC call sites."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

_CONTRACT = json.loads(Path(__file__).with_name("postgres_contract.json").read_text(encoding="utf-8"))
_OPS = {"eq": "=", "neq":"<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">=", "ilike":"ILIKE"}
_I = sql.Identifier
_S = sql.SQL

@dataclass
class Result:
    data: object

class PostgresData:
    def __init__(self, dsn):
        self.pool = ConnectionPool(
            dsn, min_size=0,max_size=4,timeout=5,open=True,
            kwargs={"connect_timeout":4,
                    "options":"-c search_path=pg_catalog,public -c statement_timeout=15000 -c lock_timeout=4000"},
        )

    def table(self, name):
        if name not in _CONTRACT["tables"]:
            raise ValueError("Unsupported database table")
        return Query(self, name)

    def rpc(self, name, params=None):
        config = _CONTRACT["rpc"].get(name)
        if config is None:
            raise ValueError("Unsupported database procedure")
        params = dict(params or {})
        allowed = dict(zip(config["args"] or [], config["types"] or []))
        if params.keys() - allowed.keys():
            raise ValueError("Unsupported procedure arguments")
        parts = [_S("{} => %s::{}").format(_I(k),_S(allowed[k])) for k in params]
        values = [_adapt(allowed[k],v) for k,v in params.items()]
        call = _S("public.{}({})").format(_I(name),_S(", ").join(parts))
        query = (_S("SELECT to_jsonb(entry) FROM {} AS entry") if config["many"] else
                 _S("SELECT to_jsonb({})")).format(call)
        return Rpc(self,query,values,config["many"])

    def run(self, query, args):
        with self.pool.connection() as c:
            return [row[0] for row in c.execute(query,args).fetchall()]

    def order_design_version_metadata(self, order_ids):
        """Read only the fields needed on print cards and in print history."""
        return self.run(
            """
            SELECT to_jsonb(metadata) FROM (
                SELECT order_id, version, created_at, content_hash,
                    document->>'mode' AS mode,
                    document->>'outputSha' AS pixel_sha,
                    document#>>'{revisionPrint,mode}' AS layered_mode,
                    document#>>'{revisionPrint,outputSha}' AS layered_sha
                FROM public.order_design_versions
                WHERE order_id = ANY(%s::text[])
                ORDER BY order_id, version DESC
            ) AS metadata
            """,
            (list(order_ids),),
        )

    def claim_print_handoffs_since(self, minimum_order_time, limit, lease_seconds):
        """Keep pre-activation work untouched; preserve the existing locked claim semantics."""
        return self.run(
            """
            WITH candidates AS (
                SELECT handoff.id
                FROM public.print_handoffs handoff
                JOIN public.orders sale ON sale.id = handoff.order_id
                CROSS JOIN public.print_handoff_control control
                WHERE handoff.marker_version = 'auto-print-handoff-v1'
                  AND handoff.created_at >= control.release_cutoff
                  AND sale.created_at_unix >= %s
                  AND ((handoff.state IN ('PENDING','RETRY')
                        AND coalesce(handoff.next_attempt_at, '-infinity'::timestamptz) <= now())
                       OR (handoff.state = 'CLAIMED' AND handoff.lease_expires_at <= now()))
                ORDER BY handoff.created_at, handoff.id
                LIMIT %s FOR UPDATE OF handoff SKIP LOCKED
            )
            UPDATE public.print_handoffs handoff
            SET state = 'CLAIMED', attempt_count = handoff.attempt_count + 1,
                lease_token = gen_random_uuid(), lease_expires_at = now() + make_interval(secs => %s),
                updated_at = now()
            FROM candidates WHERE handoff.id = candidates.id
            RETURNING to_jsonb(handoff)
            """,
            (minimum_order_time, limit, lease_seconds),
        )

    @contextmanager
    def print_order_transaction(self, order_id):
        """Use the same per-order lock as print callbacks and send claims."""
        with self.pool.connection() as connection, connection.transaction():
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('benfuwan:print-order:' || %s, 0))",
                (order_id,),
            )
            yield _PrintOrderTransaction(connection)

class _PrintOrderTransaction:
    """Run only print-job queries on the already locked connection."""
    def __init__(self, connection):
        self.connection = connection

    def print_jobs(self):
        return Query(self, "print_jobs")

    def run(self, query, args):
        return [row[0] for row in self.connection.execute(query, args).fetchall()]

@dataclass
class Rpc:
    client: PostgresData
    query: object
    values: list
    many: bool
    def execute(self):
        rows = self.client.run(self.query,self.values)
        return Result(rows if self.many else rows[0])

def _adapt(kind,value):
    return Jsonb(value) if kind == "jsonb" and value is not None else value

class _Not:
    def __init__(self,q): self.q=q
    def is_(self,field,value): return self.q._null(field,value,neg=True)

class Query:
    def __init__(self,client,table):
        self.client,self.table_name=client,table
        self.fields="*"
        self.action="select"
        self.payload=None
        self.conflict=None
        self.on_dup_ignore=False
        self.where=[]
        self.related=[]
        self.sort=[]
        self.size=None
        self.start=0
        self.join=False

    @property
    def not_(self):
        return _Not(self)

    def _col(self,key):
        rel=key.startswith("print_events.")
        if rel:
            if self.table_name!="print_jobs":
                raise ValueError("Unsupported relation")
            key=key.split(".",1)[1]
        column,sep,element=key.partition("->>")
        typ=_CONTRACT["tables"]["print_events" if rel else self.table_name].get(column)
        if typ is None:
            raise ValueError("Unsupported database column")
        ident=_I("e" if rel else "t",column)
        if sep:
            if typ!="jsonb" or element!="versionHash":
                raise ValueError("Unsupported JSON filter")
            ident=_S("{} ->> 'versionHash'").format(ident)
            typ="text"
        return ident,typ,rel

    def _append(self,rel,q,args):
        (self.related if rel else self.where).append((q,args))
        return self

    def _predicate(self,key,op,value):
        col,typ,rel=self._col(key)
        return self._append(rel,_S("{} {} %s::{}").format(col,_S(_OPS[op]),_S(typ)),[_adapt(typ,value)])

    def eq(self,k,v): return self._predicate(k,"eq",v)
    def neq(self,k,v): return self._predicate(k,"neq",v)
    def lt(self,k,v): return self._predicate(k,"lt",v)
    def lte(self,k,v): return self._predicate(k,"lte",v)
    def gt(self,k,v): return self._predicate(k,"gt",v)
    def gte(self,k,v): return self._predicate(k,"gte",v)

    def _null(self,key,value,neg=False):
        col,typ,rel=self._col(key)
        if value!="null" and value is not None:
            raise ValueError("Only null comparison is supported")
        return self._append(rel,_S("{} IS "+("NOT " if neg else "")+"NULL").format(col),[])
    def is_(self,k,v): return self._null(k,v)
    def in_(self,key,values):
        col,typ,rel=self._col(key)
        vals=list(values)
        if not vals: return self._append(rel,_S("FALSE"),[])
        marks=_S(", ").join([_S("%s::{}").format(_S(typ))]*len(vals))
        return self._append(rel,_S("{} IN ({})").format(col,marks),[_adapt(typ,v) for v in vals])

    def or_(self,expr):
        parts=[]; args=[]
        for part in expr.split(","):
            key,op,value=part.split(".",2)
            col,typ,rel=self._col(key)
            if rel or typ!="text" or op!="ilike":
                raise ValueError("Unsupported search operator")
            parts.append(_S("{} ILIKE %s").format(col));args.append(value)
        return self._append(False,_S("({})").format(_S(" OR ").join(parts)),args)

    def select(self,fields="*"):
        self.join="print_events!inner(id)" in fields.split(",")
        pick=[p.strip() for p in fields.split(",") if p.strip()!="print_events!inner(id)"]
        if pick!=["*"]:
            for field in pick:
                if "." in field or "->>" in field: raise ValueError("Unsupported selection")
                self._col(field)
        self.fields=pick
        return self

    def order(self,key,desc=False):
        col,_,rel=self._col(key)
        if rel: raise ValueError("Unsupported order")
        self.sort.append(_S("{} "+("DESC NULLS LAST" if desc else "ASC NULLS LAST")).format(col))
        return self

    def limit(self,n): self.size=int(n);return self
    def range(self,start,stop): self.start=int(start);self.size=int(stop)-int(start)+1;return self
    def insert(self,body): self.action="insert";self.payload=body;return self
    def update(self,body): self.action="update";self.payload=body;return self
    def delete(self): self.action="delete";return self
    def upsert(self,body,on_conflict=None,ignore_duplicates=False):
        self.action="upsert";self.payload=body;self.conflict=on_conflict;self.on_dup_ignore=ignore_duplicates;return self

    def _value(self,key,val):
        if "." in key or "->>" in key: raise ValueError("Invalid write column")
        _,typ,_=self._col(key)
        return _S("%s::{}").format(_S(typ)), _adapt(typ,val)

    def execute(self):
        name=_I("public",self.table_name)
        if self.related and not self.join: raise ValueError("Missing explicit relation")
        if self.join and (self.action!="select" or self.table_name!="print_jobs"):
            raise ValueError("Unsupported join")
        conditions=list(self.where)
        if self.join:
            qs=[_S("e.job_id=t.id")]+[q for q,_ in self.related]
            conditions.append((_S("EXISTS (SELECT 1 FROM public.print_events AS e WHERE {})").format(
                _S(" AND ").join(qs)),[v for _,a in self.related for v in a]))
        where=_S(" WHERE ")+_S(" AND ").join(q for q,_ in conditions) if conditions else _S("")
        where_args=[v for _,a in conditions for v in a]
        fields=_S("t.*") if self.fields in ("*",["*"]) else _S(", ").join(_I("t",p) for p in self.fields)
        if self.action=="select":
            q=_S("SELECT {} FROM {} AS t").format(fields,name)+where
            args=where_args
            if self.sort:q+=_S(" ORDER BY ")+_S(", ").join(self.sort)
            if self.size is not None: q+=_S(" LIMIT %s");args.append(self.size)
            if self.start:q+=_S(" OFFSET %s");args.append(self.start)
        elif self.action in ("update","delete"):
            if not conditions: raise ValueError("Unfiltered mutation refused")
            if self.action=="delete":
                q=_S("DELETE FROM {} AS t").format(name)+where
                args=where_args
            else:
                values=[(k,*self._value(k,v)) for k,v in self.payload.items()]
                q=_S("UPDATE {} AS t SET {}").format(name,_S(", ").join(_S("{}={}").format(_I(k),p) for k,p,_ in values))+where
                args=[v for _,_,v in values]+where_args
            q+=_S(" RETURNING ")+fields
        else:
            rows=self.payload if isinstance(self.payload,list) else [self.payload]
            if not rows:return Result([])
            keys=list(rows[0])
            if not keys or any(set(row)!=set(keys) for row in rows): raise ValueError("Unequal batch shapes")
            marks=[];args=[]
            for row in rows:
                vals=[self._value(k,row[k]) for k in keys]
                marks.append(_S("({})").format(_S(", ").join(p for p,_ in vals)))
                args.extend(v for _,v in vals)
            q=_S("INSERT INTO {} AS t ({}) VALUES {}").format(name,_S(", ").join(map(_I,keys)),_S(", ").join(marks))
            if self.action=="upsert":
                conflict=[k.strip() for k in self.conflict.split(",")] if self.conflict else _CONTRACT["pk"][self.table_name]
                if set(conflict)-set(keys):raise ValueError("Invalid upsert key")
                changed=[k for k in keys if k not in conflict]
                q+=_S(" ON CONFLICT ({})").format(_S(", ").join(map(_I,conflict)))
                if self.on_dup_ignore or not changed:q+=_S(" DO NOTHING")
                else:q+=_S(" DO UPDATE SET ")+_S(", ").join(_S("{}=excluded.{}").format(_I(k),_I(k)) for k in changed)
            q+=_S(" RETURNING ")+fields
        wrapper=(_S("SELECT to_jsonb(row) FROM ({}) AS row") if self.action=="select" else
                 _S("WITH row AS ({}) SELECT to_jsonb(row) FROM row"))
        return Result(self.client.run(wrapper.format(q),args))
