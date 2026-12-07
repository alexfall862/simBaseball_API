-- Growth curves: remove the N / F inversion.
--
-- N is the lowest potential grade and F the next one up, but at some ages
-- (29-33 when this was written) the N row had the better curve (mode 0 against
-- F's mode -1). A training-camp boon from N to F therefore landed lower, and a
-- backfire from F to N landed higher.
--
-- Fix: swap the N and F rows at every age where N's mode is above F's.
-- Idempotent: after the swap no age matches the condition, so a re-run changes
-- nothing.

DROP TEMPORARY TABLE IF EXISTS tmp_gc_nf_swap;

CREATE TEMPORARY TABLE tmp_gc_nf_swap AS
SELECT n.age,
       n.prog_min AS n_min, n.prog_mode AS n_mode, n.prog_max AS n_max,
       f.prog_min AS f_min, f.prog_mode AS f_mode, f.prog_max AS f_max
FROM growth_curves n
JOIN growth_curves f ON f.age = n.age AND f.grade = 'F'
WHERE n.grade = 'N'
  AND n.prog_mode > f.prog_mode;

UPDATE growth_curves g
JOIN tmp_gc_nf_swap s ON s.age = g.age
SET g.prog_min  = IF(g.grade = 'N', s.f_min,  s.n_min),
    g.prog_mode = IF(g.grade = 'N', s.f_mode, s.n_mode),
    g.prog_max  = IF(g.grade = 'N', s.f_max,  s.n_max)
WHERE g.grade IN ('N', 'F');

DROP TEMPORARY TABLE IF EXISTS tmp_gc_nf_swap;
