-- Additive only. No backfill, no submissions, no commerce or stock writes.
alter table public.orders add column if not exists remake_source_id text references public.orders(id);
alter table public.orders add column if not exists remake_source_version integer;
alter table public.orders add column if not exists remake_source_hash text;
create unique index if not exists orders_one_remake_per_revision
    on public.orders(remake_source_id,remake_source_version) where remake_source_id is not null;

alter table public.orders drop constraint if exists orders_unit_price_check;
alter table public.orders drop constraint if exists orders_total_check;
alter table public.orders drop constraint if exists orders_sale_or_remake_amounts;
alter table public.orders add constraint orders_sale_or_remake_amounts check (
    (remake_source_id is null and remake_source_version is null and remake_source_hash is null and unit_price>0 and total>0)
    or (remake_source_id is not null and remake_source_version is not null and remake_source_version>=2
        and remake_source_hash is not null and id like 'MK-%' and unit_price=0 and total=0));

create or replace function public.create_remanufacture_order(p_parent text,p_version integer,p_hash text,
    p_child text,p_actor text,p_document jsonb,p_child_hash text)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare
    parent public.orders%rowtype; child public.orders%rowtype; source public.print_jobs%rowtype;
    job public.print_jobs%rowtype; d jsonb; original jsonb; expected_order text;
begin
    if p_version is null or p_version<2 or p_child is null or p_child !~ '^MK-[a-f0-9]{32}$'
       or p_hash is null or p_hash !~ '^[a-f0-9]{64}$'
       or p_child_hash is null or p_child_hash !~ '^[a-f0-9]{64}$'
       or nullif(p_actor,'') is null then return null; end if;
    perform pg_advisory_xact_lock(hashtextextended('benfuwan:print-order:'||p_parent,0));
    perform pg_advisory_xact_lock(hashtextextended('order-design:'||p_parent,0));
    select * into child from public.orders where remake_source_id=p_parent and remake_source_version=p_version;
    if found then
        if child.remake_source_hash is distinct from p_hash then return null; end if;
        select * into job from public.print_jobs where order_id=child.id and attempt_no=1;
        return to_jsonb(job);
    end if;
    select * into parent from public.orders where id=p_parent for update;
    if not found or parent.status='作廢' or parent.print_path is null then return null; end if;
    if exists(select 1 from public.print_jobs j join public.orders o on o.id=j.order_id
        where (o.id=p_parent or o.remake_source_id=p_parent)
        and (j.state in ('SENDING','UNKNOWN') or coalesce(j.ambiguous_operation,'') not in ('','operator_confirmed_missing'))) then
        return null;
    end if;
    select document into original from public.order_design_versions
        where order_id=p_parent and version=p_version and content_hash=p_hash
        and version=(select max(version) from public.order_design_versions where order_id=p_parent);
    if original is null then return null; end if;
    d:=case when original->>'mode'='pixel-v1' then original else original->'revisionPrint' end;
    if coalesce(d->>'mode','') not in ('pixel-v1','layered-v1')
       or jsonb_typeof(d->'profile') is distinct from 'object'
       or coalesce(d->'proof'->>'alphaExpansion','false')='true'
       or nullif(d->>'outputPath','') is null or not coalesce(d->>'outputSha' ~ '^[a-f0-9]{64}$',false)
       or not coalesce(d->>'baseSha' ~ '^[a-f0-9]{64}$',false)
       or exists(select 1 from public.print_jobs j join public.print_events e on e.job_id=j.id
           where j.order_id=p_parent and e.event_type='MANUAL_REPRINT_AUTHORIZED'
           and e.payload_json->>'version'=p_version::text and e.payload_json->>'versionHash'=p_hash) then
        return null;
    end if;
    -- In a flattened chain the original print proof stays tied to the root V1.
    expected_order:=p_parent;
    if d->>'mode'='pixel-v1' then
        while exists(select 1 from public.orders where id=expected_order and remake_source_id is not null) loop
            select remake_source_id into expected_order from public.orders where id=expected_order;
        end loop;
    end if;
    select * into source from public.print_jobs where order_id=expected_order and id=(d->'profile'->>'sourceJobId')::uuid;
    if source.id is null or source.artwork_sha256 is distinct from d->>'baseSha' or not source.profile_complete
       or jsonb_build_object('sourceJobId',source.id,'sku_id',source.sku_id,'width_mm',source.width_mm,
           'height_mm',source.height_mm,'left_mm',source.left_mm,'top_mm',source.top_mm,'angle',source.angle,
           'copies',source.copies,'channel',source.channel,'spot_color',source.spot_color) is distinct from d->'profile' then
        return null;
    end if;
    insert into public.orders(id,customer_name,payment_method,model_id,model_name,style_id,style_name,
        unit_price,quantity,total,status,print_path,mockup_path,created_at_unix,
        remake_source_id,remake_source_version,remake_source_hash)
    values(p_child,parent.customer_name,'免付款（重製）',parent.model_id,parent.model_name,parent.style_id,
        parent.style_name,0,parent.quantity,0,'待列印',d->>'outputPath',d->>'outputPath',floor(extract(epoch from now()))::bigint,
        p_parent,p_version,p_hash);
    insert into public.order_design_versions(order_id,version,document,actor,request_id,content_hash)
    values(p_child,1,p_document,p_actor,'remake-source',p_child_hash);
    insert into public.print_jobs(id,order_id,attempt_no,manual_independent,sku_id,artwork_path,artwork_sha256,
        artwork_token_nonce,profile_complete,width_mm,height_mm,left_mm,top_mm,angle,copies,channel,spot_color,state)
    values(gen_random_uuid(),p_child,1,true,source.sku_id,d->>'outputPath',d->>'outputSha',gen_random_uuid()::text,true,
        source.width_mm,source.height_mm,source.left_mm,source.top_mm,source.angle,source.copies,source.channel,source.spot_color,'PREPARED')
    returning * into job;
    insert into public.print_events(id,job_id,event_key,event_type,payload_json)
    values(gen_random_uuid(),job.id,'remake:'||p_child,'MANUAL_REPRINT_AUTHORIZED',
        jsonb_build_object('actor',p_actor,'version',1,'versionHash',p_child_hash,'sourceOrderId',p_parent,
            'sourceVersion',p_version,'outputSha',d->>'outputSha','sourceJobId',source.id));
    return to_jsonb(job);
end;
$$;
revoke all on function public.create_remanufacture_order(text,integer,text,text,text,jsonb,text) from public,anon,authenticated;
grant execute on function public.create_remanufacture_order(text,integer,text,text,text,jsonb,text) to service_role;

create or replace function public.retain_remanufacture_history()
returns trigger language plpgsql security invoker set search_path='' as $$
begin
    if old.remake_source_id is not null or exists (
        select 1 from public.orders where remake_source_id=old.id
    ) then
        raise exception 'Remanufacture order history is retained' using errcode='23514';
    end if;
    return old;
end;
$$;
revoke all on function public.retain_remanufacture_history() from public,anon,authenticated;
grant execute on function public.retain_remanufacture_history() to service_role;
drop trigger if exists orders_retain_remanufacture_history on public.orders;
create trigger orders_retain_remanufacture_history before delete on public.orders
for each row execute function public.retain_remanufacture_history();
