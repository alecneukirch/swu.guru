-- Drop unused materialized views and their refresh functions (2026-12-18).
-- Nothing in api/, scraper/ or frontend/ reads these views. refresh_all_views()
-- also referenced a dropped view (standings_no_bane) and refresh_eternal_views()
-- referenced mv_eternal_* views that no longer exist, so every scrape run
-- errored at the refresh step (skipping _refresh_player_identities()).

DROP FUNCTION IF EXISTS refresh_all_views();
DROP FUNCTION IF EXISTS refresh_eternal_views();
DROP MATERIALIZED VIEW IF EXISTS mv_card_copy_matrix;
DROP MATERIALIZED VIEW IF EXISTS mv_card_leader_stats;
DROP MATERIALIZED VIEW IF EXISTS mv_leader_stats;

-- ── Definitions at time of drop, to restore if ever needed ──
/*
CREATE MATERIALIZED VIEW mv_leader_stats AS
 WITH match_stats AS (
         SELECT t.leader,
            sum(t.mw) AS match_wins,
            sum(t.mg) AS match_games
           FROM ( SELECT matches.p1_leader AS leader,
                    count(*) FILTER (WHERE matches.winner = 'p1'::text)::integer AS mw,
                    count(*) FILTER (WHERE matches.winner = ANY (ARRAY['p1'::text, 'p2'::text]))::integer AS mg
                   FROM matches
                  WHERE matches.p1_leader IS NOT NULL AND matches.winner IS NOT NULL
                  GROUP BY matches.p1_leader
                UNION ALL
                 SELECT matches.p2_leader,
                    count(*) FILTER (WHERE matches.winner = 'p2'::text)::integer AS count,
                    count(*) FILTER (WHERE matches.winner = ANY (ARRAY['p1'::text, 'p2'::text]))::integer AS count
                   FROM matches
                  WHERE matches.p2_leader IS NOT NULL AND matches.winner IS NOT NULL
                  GROUP BY matches.p2_leader) t
          GROUP BY t.leader
        )
 SELECT s.leader,
    s.base,
    s.world,
    e.set_code,
    count(*)::integer AS total_decks,
    count(*) FILTER (WHERE s.placement <= 8)::integer AS top8_count,
    count(*) FILTER (WHERE s.placement <= 16)::integer AS top16_count,
    count(*) FILTER (WHERE s.placement = 1)::integer AS wins,
    round(count(*) FILTER (WHERE s.placement <= 8)::numeric / NULLIF(count(*), 0)::numeric, 4) AS t8_rate,
    COALESCE(max(ms.match_wins), 0::bigint)::integer AS match_wins,
    COALESCE(max(ms.match_games), 0::bigint)::integer AS match_games,
    round(COALESCE(max(ms.match_wins), 0::bigint)::numeric / NULLIF(COALESCE(max(ms.match_games), 0::bigint), 0)::numeric, 4) AS match_win_rate
   FROM standings s
     JOIN events e ON e.id = s.event_id
     LEFT JOIN match_stats ms ON ms.leader = s.leader
  WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL AND e.player_count IS NOT NULL AND (e.event_level IS NULL OR (e.event_level = ANY (ARRAY['Planetary Qualifier'::text, 'Sector Qualifier'::text, 'Regional Championship'::text, 'Galactic Championship'::text])))
  GROUP BY s.leader, s.base, s.world, e.set_code;

CREATE INDEX mv_leader_stats_leader_idx ON public.mv_leader_stats USING btree (leader);
CREATE INDEX mv_leader_stats_set_code_idx ON public.mv_leader_stats USING btree (set_code);

CREATE MATERIALIZED VIEW mv_card_leader_stats AS
 WITH leader_totals AS (
         SELECT s.leader,
            e.set_code,
            count(DISTINCT s.id)::integer AS leader_total_decks,
            count(DISTINCT s.id) FILTER (WHERE s.placement <= GREATEST(ceil(e.player_count::numeric * 0.08)::integer, 1))::integer AS leader_total_t8s
           FROM standings s
             JOIN events e ON e.id = s.event_id
             JOIN ( SELECT DISTINCT decklist_cards.standing_id
                   FROM decklist_cards) dc_any ON dc_any.standing_id = s.id
          WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL AND e.player_count IS NOT NULL AND (e.event_level IS NULL OR (e.event_level = ANY (ARRAY['Planetary Qualifier'::text, 'Sector Qualifier'::text, 'Regional Championship'::text, 'Galactic Championship'::text])))
          GROUP BY s.leader, e.set_code
        ), card_leader AS (
         SELECT dc.card_name,
            s.leader,
            e.set_code,
            dc.is_sideboard,
            count(DISTINCT s.id)::integer AS deck_count,
            round(sum(dc.quantity)::numeric / NULLIF(count(DISTINCT s.id), 0)::numeric, 2) AS avg_copies,
            count(DISTINCT s.id) FILTER (WHERE s.placement <= GREATEST(ceil(e.player_count::numeric * 0.08)::integer, 1))::integer AS t8_count
           FROM decklist_cards dc
             JOIN standings s ON s.id = dc.standing_id
             JOIN events e ON e.id = s.event_id
          WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL AND e.player_count IS NOT NULL AND (e.event_level IS NULL OR (e.event_level = ANY (ARRAY['Planetary Qualifier'::text, 'Sector Qualifier'::text, 'Regional Championship'::text, 'Galactic Championship'::text])))
          GROUP BY dc.card_name, s.leader, e.set_code, dc.is_sideboard
        )
 SELECT cl.card_name,
    cl.leader,
    cl.set_code,
    cl.is_sideboard,
    cl.deck_count,
    cl.avg_copies,
    cl.t8_count,
    lt.leader_total_decks,
    lt.leader_total_t8s,
    round(cl.deck_count::numeric / NULLIF(lt.leader_total_decks, 0)::numeric, 4) AS inclusion_rate,
    round(cl.t8_count::numeric / NULLIF(lt.leader_total_t8s, 0)::numeric, 4) AS t8_inclusion_rate
   FROM card_leader cl
     JOIN leader_totals lt ON lt.leader = cl.leader AND NOT lt.set_code IS DISTINCT FROM cl.set_code;

CREATE UNIQUE INDEX mv_card_leader_stats_pk ON public.mv_card_leader_stats USING btree (card_name, leader, is_sideboard, COALESCE(set_code, ''::text));

CREATE MATERIALIZED VIEW mv_card_copy_matrix AS
 WITH deck_config AS (
         SELECT s.id AS standing_id,
            s.leader,
            s.placement,
            e.player_count,
            e.set_code,
            md.card_name,
            md.quantity AS md_copies,
            COALESCE(sb.quantity, 0) AS sb_copies
           FROM standings s
             JOIN events e ON e.id = s.event_id
             JOIN decklist_cards md ON md.standing_id = s.id AND md.is_sideboard = false
             LEFT JOIN decklist_cards sb ON sb.standing_id = s.id AND sb.is_sideboard = true AND sb.card_name = md.card_name
          WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL AND e.player_count IS NOT NULL AND (e.event_level IS NULL OR (e.event_level = ANY (ARRAY['Planetary Qualifier'::text, 'Sector Qualifier'::text, 'Regional Championship'::text, 'Galactic Championship'::text])))
        ), leader_baselines AS (
         SELECT s.leader,
            e.set_code,
            count(*)::integer AS total_decks,
            count(*) FILTER (WHERE s.placement <= GREATEST(ceil(e.player_count::numeric * 0.08)::integer, 1))::integer AS total_t8s
           FROM standings s
             JOIN events e ON e.id = s.event_id
          WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL AND e.player_count IS NOT NULL AND (e.event_level IS NULL OR (e.event_level = ANY (ARRAY['Planetary Qualifier'::text, 'Sector Qualifier'::text, 'Regional Championship'::text, 'Galactic Championship'::text])))
          GROUP BY s.leader, e.set_code
        )
 SELECT dc.card_name,
    dc.leader,
    dc.set_code,
    dc.md_copies,
    dc.sb_copies,
    count(*)::integer AS deck_count,
    count(*) FILTER (WHERE dc.placement <= GREATEST(ceil(dc.player_count::numeric * 0.08)::integer, 1))::integer AS t8_count,
    round(count(*) FILTER (WHERE dc.placement <= GREATEST(ceil(dc.player_count::numeric * 0.08)::integer, 1))::numeric / NULLIF(count(*), 0)::numeric, 4) AS t8_rate,
    round(count(*) FILTER (WHERE dc.placement <= GREATEST(ceil(dc.player_count::numeric * 0.08)::integer, 1))::numeric / NULLIF(count(*), 0)::numeric / NULLIF(lb.total_t8s::numeric / NULLIF(lb.total_decks, 0)::numeric, 0::numeric), 4) AS conversion
   FROM deck_config dc
     JOIN leader_baselines lb ON lb.leader = dc.leader AND NOT lb.set_code IS DISTINCT FROM dc.set_code
  GROUP BY dc.card_name, dc.leader, dc.set_code, dc.md_copies, dc.sb_copies, lb.total_decks, lb.total_t8s;

CREATE UNIQUE INDEX idx_mv_ccm_pk ON public.mv_card_copy_matrix USING btree (card_name, leader, COALESCE(set_code, ''::text), md_copies, sb_copies);
CREATE INDEX idx_mv_ccm_card ON public.mv_card_copy_matrix USING btree (card_name);
CREATE INDEX idx_mv_ccm_leader ON public.mv_card_copy_matrix USING btree (leader);

*/
