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
rc as (select artist_id, max(checked_at)::date d from gtm.role_check where artist_id is not null group by 1)
select a.artist_id, sc.source_id as soundcharts_id, a.name, a.country as home_country,
  (select string_agg(distinct m, '; ') from (select a.country m union select l.market from links l where l.artist_id=a.artist_id and l.role='management') x where m is not null) as markets,
  initcap(a.final_call) as call, a.call_source, a.latest_call as rules_call, a.dan_call,
  score.fit_judgement as score_run_judgement, score.run_id as score_run,
  a.listeners as spotify_monthly_listeners,
  coalesce(g.genres, score.genre) as genre,
  (select string_agg(l.company_name, ' | ' order by l.review_status, l.company_name) from links l where l.artist_id=a.artist_id and l.role='management') as mgmt_company,
  (select string_agg(l.company_id::text, ' | ' order by l.review_status, l.company_name) from links l where l.artist_id=a.artist_id and l.role='management') as mgmt_company_id,
  (select string_agg(l.review_status, ' | ' order by l.review_status, l.company_name) from links l where l.artist_id=a.artist_id and l.role='management') as mgmt_link_status,
  (select string_agg(l.source_type || coalesce(': ' || l.source, ''), ' | ' order by l.review_status, l.company_name) from links l where l.artist_id=a.artist_id and l.role='management') as mgmt_source,
  (select string_agg(c.person_name || ' (' || c.contact_role || ', ' || c.territory || coalesce(', ' || c.company_name, '') || ', ' || c.review_status || ')', ' | ' order by c.person_name) from contacts c where c.artist_id=a.artist_id and c.contact_role in ('manager','day_to_day_manager')) as named_managers,
  (select string_agg(case when c.email is not null then 'yes' else 'no' end, ' | ' order by c.person_name) from contacts c where c.artist_id=a.artist_id and c.contact_role in ('manager','day_to_day_manager')) as manager_email_yn,
  (select string_agg(coalesce(c.email,''), ' | ' order by c.person_name) from contacts c where c.artist_id=a.artist_id and c.contact_role in ('manager','day_to_day_manager')) as manager_emails,
  (select string_agg(case when c.linkedin_url is not null then 'yes' else 'no' end, ' | ' order by c.person_name) from contacts c where c.artist_id=a.artist_id and c.contact_role in ('manager','day_to_day_manager')) as manager_linkedin_yn,
  (select string_agg(coalesce(c.linkedin_url,''), ' | ' order by c.person_name) from contacts c where c.artist_id=a.artist_id and c.contact_role in ('manager','day_to_day_manager')) as manager_linkedins,
  (select string_agg(c.person_name || ' (' || c.contact_role || ', ' || c.territory || ')', ' | ' order by c.territory) from contacts c where c.artist_id=a.artist_id and c.is_best_poc) as best_point_of_contact,
  (select string_agg(l.company_name || ' (' || l.review_status || ')', ' | ') from links l where l.artist_id=a.artist_id and l.role='agency') as agent_company,
  (select string_agg(l.company_name || ' (' || l.review_status || ')', ' | ') from links l where l.artist_id=a.artist_id and l.role='label') as label,
  case when exists (select 1 from links l where l.artist_id=a.artist_id and l.source_type='rostr') or exists (select 1 from contacts c where c.artist_id=a.artist_id and c.source_type='rostr') then 'yes' else 'no' end as rostr_sourced,
  '' as rostr_slug,
  greatest((select max(l.last_seen) from links l where l.artist_id=a.artist_id), (select max(c.checked_at) from contacts c where c.artist_id=a.artist_id), rc.d) as team_last_checked
from acts a
left join sc on sc.artist_id=a.artist_id
left join score on score.artist_id=a.artist_id
left join review_src.act_genres g on g.artist_id=a.artist_id
left join rc on rc.artist_id=a.artist_id
order by a.final_call, a.listeners desc nulls last, a.name
) to stdout with csv header;
