copy (
with pp as (
  select pr.person_id,
    coalesce(pc.name, (select f.value from ops.person_fact f where f.person_id=pr.person_id and f.field='name' and f.review_status<>'rejected' order by f.id desc limit 1)) name,
    coalesce(pc.email, (select f.value from ops.person_fact f where f.person_id=pr.person_id and f.field='email' and f.review_status<>'rejected' order by f.id desc limit 1)) email,
    coalesce(pc.linkedin_url, (select f.value from ops.person_fact f where f.person_id=pr.person_id and f.field='linkedin_url' and f.review_status<>'rejected' order by f.id desc limit 1)) linkedin_url,
    coalesce(pc.title, (select f.value from ops.person_fact f where f.person_id=pr.person_id and f.field='title' and f.review_status<>'rejected' order by f.id desc limit 1)) title
  from ops.person pr left join ops.person_current pc on pc.person_id=pr.person_id),
acts as (
  select a.*, coalesce(a.dan_call, a.latest_call) as final_call,
         case when a.dan_call is not null then 'dan_review' else 'targeting_rules' end as call_source
  from review_src.act a where coalesce(a.dan_call, a.latest_call) in ('fit','maybe')),
links as (
  select l.artist_id, l.company_id, coalesce(ca.name, l.company_name) company_name, ca.market_id market, l.role,
         l.review_status, l.source_type, tl.source, l.last_seen
  from review_src.act_links l
  left join ops.company_any ca on ca.company_id = l.company_id
  left join ops.team_link tl on tl.id = l.link_id
  where l.artist_id in (select artist_id from acts)
    and (l.review_status = 'pending' or (l.is_current and l.status = 'current'))),
contacts as (
  select c.artist_id, c.person_id, coalesce(c.person_name, q.name, '(no name held)') person_name, coalesce(c.email,q.email) email, coalesce(c.linkedin_url,q.linkedin_url) linkedin_url, coalesce(c.title,q.title) title, c.contact_role, c.territory,
         c.company_id, c.company_name, 'approved' as review_status, c.is_best_poc, c.source_type, c.checked_at
  from ops.artist_contact_current c left join pp q on q.person_id=c.person_id where c.is_current and c.artist_id in (select artist_id from acts)
  union all
  select l.artist_id, l.person_id, coalesce(p.name,'(no name held)'), p.email, p.linkedin_url, p.title, l.contact_role, l.territory,
         ops.canonical_company_id(l.company_id), co.name, 'pending', false, l.source_type, l.as_of
  from ops.artist_contact_link l
  left join pp p on p.person_id = l.person_id
  left join ops.company_any co on co.company_id = ops.canonical_company_id(l.company_id)
  where l.review_status = 'pending' and l.status = 'current' and l.artist_id in (select artist_id from acts)
    and not exists (select 1 from ops.artist_contact_current c left join pp q on q.person_id=c.person_id where c.is_current and c.artist_id = l.artist_id and c.person_id = l.person_id and c.contact_role = l.contact_role)),
sc as (select distinct on (artist_id) artist_id, source_id from review_src.act_ids where id_source='soundcharts' order by artist_id, source_id),
score as (select distinct on (artist_id) artist_id, fit_judgement, genre, run_id from gtm.artist_score_current where artist_id is not null order by artist_id, as_of desc nulls last),
rc as (select artist_id, max(checked_at)::date d from gtm.role_check where artist_id is not null group by 1),
ml as (select distinct l.company_id, l.artist_id, l.review_status from links l where l.role='management'),
cos as (select company_id, bool_or(review_status='approved') any_approved, bool_or(review_status='pending') any_pending from ml group by 1),
ca as (select ml.company_id, a.artist_id, a.name, a.final_call, a.listeners from ml join acts a using (artist_id) group by 1,2,3,4,5),
rt as (
  select w.company_id, coalesce(w.artist_name,'(company level)') || ': ' || w.stage || ' via ' || coalesce(nullif(concat_ws(' / ', w.via_person, w.via_org),''),'(no connector)') || coalesce(' to ' || w.target_name,'') || ' [' || w.how || coalesce(', strength ' || w.strength,'') || ', ways_in ' || coalesce(w.stage_as_of, w.as_of)::text || ']' txt
  from review_src.ways_in w where w.company_id in (select company_id from cos)
  union all
  select r.company_id, coalesce(r.artist_name,'(company level)') || ': ' || r.status || ' via ' || coalesce(nullif(concat_ws(' / ', r.via_person, r.via_org),''),'(no connector)') || coalesce(' to ' || r.target_person,'') || ' [' || coalesce('rating ' || r.rating || ', ','') || 'route ' || r.status_date::text || ']'
  from ops.route_current r where r.company_id in (select company_id from cos))
select c.company_id, co.name, co.market_id as market, co.company_type,
  case when c.any_approved and c.any_pending then 'approved+pending' when c.any_approved then 'approved' else 'pending' end as link_status,
  (select string_agg(h.hubspot_company_id, ' | ') from ops.company_hubspot h where h.company_id=c.company_id) as hubspot_company_id,
  cc.website, '' as linkedin_url,
  (select count(*) from ca where ca.company_id=c.company_id and ca.final_call='fit') as fit_acts,
  (select count(*) from ca where ca.company_id=c.company_id and ca.final_call='maybe') as maybe_acts,
  (select string_agg(name || ' (' || coalesce(listeners::text,'?') || ')', ' | ' order by listeners desc nulls last) from (select * from ca where ca.company_id=c.company_id order by listeners desc nulls last limit 5) t) as top5_acts_by_listeners,
  (select sum(listeners) from ca where ca.company_id=c.company_id) as sum_listeners_fit_maybe,
  (select count(distinct ca.artist_id) from ca join contacts k on k.artist_id=ca.artist_id and k.contact_role in ('manager','day_to_day_manager') where ca.company_id=c.company_id) as acts_with_named_manager,
  (select string_agg(distinct k.person_name || ' (email ' || case when k.email is not null then 'yes' else 'no' end || ', linkedin ' || case when k.linkedin_url is not null then 'yes' else 'no' end || ', ' || k.review_status || ')', ' | ') from ca join contacts k on k.artist_id=ca.artist_id and k.contact_role in ('manager','day_to_day_manager') where ca.company_id=c.company_id and (k.company_id is null or k.company_id=c.company_id)) as named_managers_on_these_acts,
  (select string_agg(p.name || ' (email ' || case when p.email is not null then 'yes' else 'no' end || ', linkedin ' || case when p.linkedin_url is not null then 'yes' else 'no' end || case when p.checked then ', checked' else '' end || ')', ' | ' order by p.acts desc nulls last, p.name) from review_src.company_people p where p.company_id=c.company_id) as people_held_at_company,
  (select string_agg(txt, ' || ') from rt where rt.company_id=c.company_id) as ways_in_routes,
  '' as hubspot_stage
from cos c
left join ops.company_any co on co.company_id=c.company_id
left join ops.company_current cc on cc.company_id=c.company_id
order by fit_acts desc, sum_listeners_fit_maybe desc nulls last
) to stdout with csv header;
