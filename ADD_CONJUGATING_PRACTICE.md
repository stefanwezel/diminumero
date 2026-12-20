# Verb-Conjugation Practice in diminumero

This guide explains how the verb-conjugation practice section works and how to
maintain or extend it: regenerating the global verb pools, adjusting a language's
tense checklist, and how to add another conjugation language. The section
supports **Spanish, Italian, German and English** today.

Related guides:
- [ADD_NUMBERS.md](ADD_NUMBERS.md) — add a new language's number deck.
- [ADD_LISTENING_EXERCISES.md](ADD_LISTENING_EXERCISES.md) — add the Listening quiz.
- [ADD_LEARNING_MATERIALS.md](ADD_LEARNING_MATERIALS.md) — add the *numbers* Learn page (a
  sibling of the conjugation Learn page described below).

## Overview

The conjugation section (login required) lets a user build a personal pool of
verbs **per language** and drill conjugations across a curated set of tenses
and the pronoun slots (six, or five for English). The question space for a practice session is
**user's verbs × selected tenses × selected persons**, all scoped to one
language.

Conjugations are **not** computed at runtime. They come from a committed global
pool per language generated offline; the app only reads the committed JSON.

## Moving Parts

| File | Role |
|------|------|
| `conjugation_config.py` (project root) | `CONJ_LANGS` — one entry per conjugation language with `tenses` (usefulness-ranked checklist; each `key` matches the language's JSON), `persons` (the pronoun slots), `optional_person_index` (the user-toggleable slot: vosotros/4 for Spanish, `None` for the others), and `hint_model_verbs`. Plus `CONJ_QUESTIONS_DEFAULT = 10` and the lang-aware helpers `conj_tenses()`, `conj_persons()`, `tense_label()`, `tense_hint()`, `person_label()`. |
| `languages/es/conjugations.json` | The committed Spanish pool (~840 popular verbs × the curated tenses). Each tense → a 6-element list aligned to `[yo, tú, él/ella/usted, nosotros, vosotros, ellos]`, with `null` where a person has no form. Kept in frequency order so autocomplete ranks common verbs first. |
| `languages/it/conjugations.json` | The committed Italian pool (~250 popular verbs). Slots: `[io, tu, lui/lei, noi, voi, loro]`. Composite tenses store the masculine citation form ("sono andato", "siamo andati"); essere-auxiliary verbs are curated in the generator's `ESSERE_VERBS`. |
| `languages/de/conjugations.json` | The committed German pool (~215 popular verbs). Slots: `[ich, du, er/sie/es, wir, ihr, sie/Sie]`. Composite tenses are stored as full multi-word strings ("habe gemacht", "werde aufstehen"); separable verbs split in finite forms ("stehe auf"). |
| `languages/en/conjugations.json` | The committed English pool (~485 popular verbs). **Five** slots, not six: `[I, you, he/she/it, we, they]`, since "you" has one form for one person and for several. British forms. Cells are null where a form isn't used: stative verbs have no continuous tenses, and modals (`can`, `may`, `must`) only exist in the tenses listed for them. |
| `languages/en/conjugation_variants.json` | The other forms British usage accepts for a stored one, as `{verb: {tense: {stored form: [others]}}}` ("learnt" also "learned", "realise" also "realize"). Generated with the pool; read through `ConjugationPool.get_form_variants()` by `_conj_acceptable_answers()`. A second spelling of the base form is a second spelling of the verb, so "realize" also works in the add box, autocomplete and card matching. |
| `languages/conjugation_loader.py` | Shared `ConjugationPool` class (lazy JSON load, `verb_exists`, `get_verb_forms`, `search_verbs` with accent-folding, plus `get_form_variants` and `canonical_infinitive` for a language with a variants file). |
| `languages/<code>/conjugations.py` | Thin per-language module instantiating `ConjugationPool` and re-exporting its methods. `app.py` maps lang → that `pool` in `CONJ_POOLS`. |
| `tools/generate_conjugations.py` | PEP-723 generator for the Spanish JSON (drives the `verbecc` library). |
| `tools/generate_conjugations_it.py` | PEP-723 generator for the Italian JSON (also verbecc). Italian quirks handled in extraction: the congiuntivo's "che " lead-in, the imperative's "-" placeholder, slash-joined alternatives, gender variants, and a curated `ESSERE_VERBS` set that force-rebuilds composite tenses (verbecc wrongly gives avere to piacere/riuscire). ~29 self-checks. |
| `tools/generate_conjugations_de.py` | PEP-723 generator for the German JSON. verbecc has no German support, so this is a **self-contained rule engine**: weak verbs by rule, strong/mixed/modal verbs from an explicit `IRREGULAR`/`FULL_OVERRIDES` table, separable verbs from `SEPARABLE`, sein-auxiliary verbs from `SEIN_VERBS`. Ends with ~65 hard-coded self-checks that abort generation on any wrong form. |
| `tools/generate_conjugations_en.py` | PEP-723 generator for both English JSON files. verbecc has no English either, so this is a self-contained rule engine like the German one: the -s/-ed/-ing spelling rules, irregular verbs from `IRREGULAR`, gaps from `STATIVE_VERBS` and `DEFECTIVE`, accepted variants from `ALTERNATE_PARTS` and `IZE_VERBS`. ~110 self-checks. |
| `models.py` | `VerbCard` (a user's verb + `lang` + rolling score) and `ConjugationStat` (per-`(lang, tense, person)` tally + rolling score, for the insights dashboard and the prioritized drill). |
| `static/js/conjugate.js` | Wires the `/<lang>/conjugate` manage page (autocomplete, settings, start, the insights redrawn as the settings change). Reads the page language from the add-section's `data-lang` and sends it on every `/api/verbs*` call; reads the delete endpoint from `data-delete-base`. The verb list's sort is the cards page's `cards_sort.js`, under its own `localStorage` key. |

## Data Model

- **`VerbCard(user_sub, lang, infinitive, times_practiced, times_correct, recent_results, ...)`** —
  one verb a user added to their pool for one language (`lang`, default/server-default
  `"es"`). Holds only the infinitive; conjugations come from that language's global
  pool (validated at add time). Same `score`/`record_attempt` scoring as `Card`
  (rolling 10-attempt history).
- **`ConjugationStat(user_sub, lang, tense_key, person_index, times_practiced, times_correct, ...)`** —
  per-`(lang, tense, person)` practice tally, one row per
  `(user_sub, lang, tense_key, person_index)` (unique constraint `uq_conjstat_dim`).
  `VerbCard` already scores the *verb* dimension; this table adds the other two so
  the insights dashboard can rank which tenses and pronouns to practice, per
  language, and the prioritized drill can ask them more often. A row spans every
  verb. Scored like `Card` and `VerbCard`: lifetime counters, a 10-attempt
  `recent_results` window that `score` reads (so a tense learnt late stops counting
  as weak) and `last_practiced_at` for spacing. Rows are recorded per attempt by
  `_record_conjugation_stat()`.

## Routes

The page/practice routes are namespaced under `/<lang_code>/` (e.g. `/es/conjugate`,
`/de/conjugate`) and `_require_conjugation_lang(lang_code)` 404s any language without
`has_conjugation` (`get_languages_with_conjugation()` in `languages/config.py`).
Templates link to them via `url_for(..., lang_code=...)`; globally-rendered templates
(nav, home, language cards) use the `conjugation_lang` context-processor variable,
which follows the session's learn language when it has a conjugation section and
falls back to `DEFAULT_CONJUGATION_LANG` (`"es"`). The `/api/verbs*` endpoints stay
un-namespaced but take a `lang` parameter (query string on the search, JSON body
elsewhere) that defaults to `"es"`; `/api/conjugate/validate` reads the language
from the active practice session.

- `/<lang_code>/conjugate` — manage page: add-verb form with autocomplete, practice
  settings (tense checklist, optional-person toggle where the language has one,
  difficulty, sampling, after-reveal mode, count) + Start, a foldable insights
  dashboard (shown once any attempt exists), and the user's verb list for that
  language with each verb's score ring, sortable like the cards list. The dashboard is
  built by `_build_conjugate_dashboard_stats()`: a matrix of tenses / verbs / pronouns
  × unpracticed / weak / needs work, each cell counting its members with a Recap
  button, and under it each practised tense and each pronoun by name with its ring,
  weakest first, as the cards dashboard lists cards. Tenses count whether or not they
  are ticked in the form; only vosotros follows its tick. Under the box, never folded,
  "Tenses you haven't practiced yet" lists the rest in the configured order, each a
  button that starts a round on it alone.
- `/api/verbs/search?q=&lang=` — autocomplete from that language's pool, excluding owned verbs.
- `/api/verbs` (POST, JSON `{infinitive, lang}`) — add a verb; rejects verbs not in that
  language's pool with `{"unsupported": true}` (JS shows a popup). `/api/verbs/<id>`
  (DELETE) and `/<lang_code>/conjugate/<id>/delete` (POST fallback) remove a verb.
- `/<lang_code>/conjugate/practice/start` (POST) — builds a session from selected `tenses`,
  `include_vosotros` (ignored for languages without an optional person), `difficulty`
  (advanced/hardcore), `sampling_mode`, `reveal_mode` (`type`/`click`), `count`
  (default 10). Prioritized sampling picks a verb with `_pick_weighted_card()`, then the
  tense and person with the same weight over that cell's `ConjugationStat`
  (`_pick_weighted_cell()`). The session state stores its `lang`; requests for another
  language's practice/results leave it untouched.
- `/<lang_code>/conjugate/practice` (GET/POST) — prompt is verb + pronoun + tense; typed answer
  checked with `check_answer_advanced`; reveal/next with type-to-continue (reuses
  `cards_practice_reveal.js`) or a click; advanced mode highlights words live. Each attempt
  updates the owning `VerbCard` and the matching `ConjugationStat`.
- `/<lang_code>/conjugate/practice/results` — final score, clears state.
- `/api/conjugate/validate` (POST) — word-by-word feedback (disabled in hardcore).
- **Friend challenges with verbs** run on the three practice routes above: the
  "Challenge friends" button on `/<lang_code>/conjugate` posts the practice
  settings to `/challenge` with `kind=verbs`, and the friend plays ten questions
  drawn from the creator's verbs, with no account needed and no hint. Their
  challenge page lists the verbs so they can add the ones they lack. A new
  conjugation language is offered there with no extra work once it has
  `has_conjugation`. See "Friend challenges" in CLAUDE.md.
- `/<lang_code>/learn/conjugations` — the **conjugation Learn page**. See
  [Conjugation Learn Page](#conjugation-learn-page) below.

## Conjugation Learn Page

Separate from the *numbers* Learn page (`/<lang_code>/learn`, see
[ADD_LEARNING_MATERIALS.md](ADD_LEARNING_MATERIALS.md)), the conjugation section has its own
reference page at `/<lang_code>/learn/conjugations`. The mode-selection page (`templates/index.html`)
surfaces both as side-by-side cards in the `learn-cta` block — **"Learn numbers"**
(`learn_nav_button`, gated on `has_learn_materials`) and **"Learn conjugations"**
(`learn_nav_conjugations_button`, gated on `has_conjugation_materials`).

Moving parts:

| Piece | Role |
|------|------|
| `has_conjugation_materials` flag in `languages/config.py` | Marks a language as having a conjugation Learn page. `get_languages_with_conjugation_materials()` derives the enabled list (combined with `ready: True`); the `learn_conjugations()` route, `mode_selection()`, and `sitemap_xml()` all read from it — no hardcoded language. |
| `learn_conjugations()` route in `app.py` | Serves `templates/learn_conjugations_<lang>_<ui_lang>.html`, falling back to `_en` (same UI-language pattern as the numbers `learn()` route). |
| `templates/learn_conjugations_<lang>_<ui>.html` | The pages themselves (`_en` required; Spanish also has `_es`/`_de`, Italian `_it`, German `_de`; English ships in all 8 UI languages, because its readers are mostly not English speakers; others fall back). Reuse the `learn-*` CSS classes and the `_learn_conjugations_jsonld.html` include. The footer CTA links to `/<lang>/conjugate` (`conjugate_start_btn`). |
| Translation keys | `learn_nav_conjugations_button` / `learn_nav_conjugations_desc` (the index card) and the per-language `seo_title_learn_conj_<lang>` / `meta_desc_learn_conj_<lang>` (page + JSON-LD), in `translations.py`. |

To add a new UI-language variant, copy `learn_conjugations_<lang>_en.html` to
`learn_conjugations_<lang>_<ui>.html` and translate the prose (keep the verb forms unchanged).

## Regenerating the Global Verb Pools

The pools are generated offline and committed; the app only reads them.

```bash
uv run tools/generate_conjugations.py      # Spanish (verbecc-based)
uv run tools/generate_conjugations_it.py   # Italian (verbecc-based)
uv run tools/generate_conjugations_de.py   # German (self-contained rule engine)
uv run tools/generate_conjugations_en.py   # English (self-contained rule engine)
```

`--limit N` on any of them prints the first N verbs and writes nothing, because a
truncated pool on disk would reject most verbs as unsupported.

Spanish notes:
- **`verbecc` is a generation-only dependency.** It is declared inline in the
  script's PEP-723 header, **never** in `pyproject.toml` — the running app reads the
  committed JSON and does not import verbecc.
- The script monkeypatches a `verbecc` voseo bug and rebuilds a few
  verbecc-defective regular verbs (`pasar`, `resultar`, `suceder`) from a regular
  proxy. Verbs `verbecc` can't conjugate correctly are auto-dropped.

German notes:
- No third-party dependency. Weak verbs are conjugated by rule (including the
  linking `-e-` for `-t/-d` stems, du-contraction after `-s/-ß/-x/-z`, and the
  `-eln/-ern` contractions); strong/mixed verbs carry their stems in `IRREGULAR`;
  sein/haben/werden, the modals and wissen live in `FULL_OVERRIDES`.
- Adding a verb = append it to `POPULAR_VERBS` (frequency position matters for
  autocomplete ranking) and, if it isn't weak, add its `IRREGULAR` entry; if it's
  separable, add a `SEPARABLE` entry (its base must be conjugatable); if it takes
  *sein* in the Perfekt, add it to `SEIN_VERBS` (checked on the full verb, so
  `aufstehen` is listed even though `stehen` takes *haben*).
- The script ends with ~65 self-checks (`EXPECTED`); extend them when you touch
  the engine rules.

English notes:
- No third-party dependency. A verb missing from `IRREGULAR` is conjugated as
  regular, so adding an irregular verb without its entry silently produces
  "goed". Cross-check new verbs against an outside source; the pool was checked
  against `lemminflect` (`uv run --with lemminflect`) when it was written.
- Adding a verb = append it to `POPULAR_VERBS`, plus an `IRREGULAR` entry if it
  isn't regular, a `DOUBLE_FINAL` entry if it has more than one syllable and
  doubles its last consonant (stress can't be read off the spelling: admitted,
  visited), and a `STATIVE_VERBS` entry if "I am ___ing" isn't normal English.
- **The deck is British, as the flag says.** American-only forms ("traveled",
  "gotten", "fit" as a past) are marked wrong, as `two hundred thirty-four` is in
  the number deck. A form goes in `ALTERNATE_PARTS` only if British usage accepts
  it too.
- A cell is 5 elements, and the practice hint table indexes forms by row, so
  `persons` must stay positionally aligned with the JSON lists. A slot can't be
  hidden by leaving it out of `persons`.

All pools are kept in frequency order so autocomplete ranks common verbs first.
After regenerating, run
`uv run pytest tests/test_conjugate.py tests/test_conjugate_it.py tests/test_conjugate_de.py tests/test_conjugate_en.py`
and spot-check a few verbs in the app.

## Adjusting a Tense Checklist

Edit the language's `tenses` list in `CONJ_LANGS` (`conjugation_config.py`). Each entry needs:
- `key` — must match a tense key present in that language's `conjugations.json`
  (e.g. `"indicativo/presente"`, `"indikativ/praesens"`). If you add a tense whose
  key isn't generated into the JSON, the generator must be updated to emit it first.
- `label_en` / `label_native` — display labels (native is shown when the UI language
  equals the conjugated language; English has no separate native wording, so it
  leaves this out).
- `hint_en` / `hint_native` — the one-line pattern blurb for the practice Hint, same
  rule.
- `default_on` — whether the checkbox starts ticked on the settings page.

A verb that doesn't do what its tense's label and blurb describe gets an entry in the
language's optional `verb_overrides` (`{verb: {tense key: {"label": ..., "hint": ...}}}`).
English uses it for the modals, which take no -s and can't follow "would". A hint
override replaces the pattern table as well as the blurb, because the table would
teach exactly what the verb doesn't do.

The pronoun slots live in the language's `persons` list; `optional_person_index`
names the one user-toggleable slot (Spanish vosotros, index 4) or is `None`
(the others — the template then hides the toggle entirely).

## Extending to Another Language

With the per-language refactor in place, adding another conjugation language
means:
1. A generator + committed `languages/<code>/conjugations.json` (verbecc covers
   ca/es/fr/it/pt/ro — start from the Italian generator; otherwise write a rule
   engine like the German one).
2. A thin `languages/<code>/conjugations.py` (copy the German one) and an entry for
   its `pool` in `CONJ_POOLS` in `app.py`.
3. A `CONJ_LANGS["<code>"]` entry in `conjugation_config.py` (tenses, persons,
   optional person, hint model verbs).
4. `has_conjugation: True` (and optionally `has_conjugation_materials: True` +
   `learn_conjugations_<code>_en.html`) on the language in `languages/config.py`.
5. Per-language translation keys: `conjugate_title_<code>`,
   `conjugate_add_placeholder_<code>`, `conjugate_flash_unsupported_<code>` (and
   `seo_title_learn_conj_<code>` / `meta_desc_learn_conj_<code>` for the Learn page).
6. Tests mirroring `tests/test_conjugate_it.py` (pool spot-checks, lang scoping).

The language then also gets `/<code>/conjugation-cheat-sheet` with no further work:
it reads the first five `tenses`, `hint_model_verbs` and the pool's frequency order, and
joins the sitemap and the cross-links by itself. Keep the JSON in frequency order, because
the "20 most common verbs" on that page are simply the first 20. It is published in English and in the
language itself (`?hl=<code>`), since those are the two languages with `label_native`/`hint_native` tense text.

No model or route changes are needed — `VerbCard`/`ConjugationStat` already carry
`lang` and the routes are namespaced.

## Index-card ↔ conjugation sync

Index cards and the conjugation pools are linked purely **by value** (no DB link,
no migration) — the sync is **additive only**, so deleting one side never touches
the other. A card matches a verb when its front *or* back is an exact pool
infinitive in *any* conjugation language (`_card_verb_match` in `app.py` returns
`(lang, infinitive)`, trying the front first, then the back, languages in registry
order); the matching side becomes the stored infinitive.

**English is opt-in** (`card_scan_opt_in` in `CONJ_LANGS`). The automatic scan leaves
it out: for most people English is the side their cards carry as the *translation*,
and its verbs are spelled like its nouns, so "book / Buch" would be offered as a verb
and "live / vivir" would stop meaning the Spanish one. The exception is someone
learning English (`session["learn_language"]`): the scan then tries the English pool
first, on both sides, so "go / gehen" offers "go" and never "gehen". Passing a language
to `_card_verb_match()` searches that one pool, which is what `/en/conjugate` and its
import button do. "to go" on a card, in the add-verb box or in autocomplete all mean
"go" (`infinitive_particle` in `CONJ_LANGS`; the modals in `no_infinitive` are
cited without it, so the cheat sheet heads them "can"), and "realize" means the stored "realise"
(`ConjugationPool.canonical_infinitive()`, derived from the variants file).

**A batch import always shows a checklist first** (`static/js/verb_import_picker.js`,
`templates/_verb_import_modal.html`). A card side can be spelled like a verb without
being one ("Land / country" lowercases to the verb "land"), and only the person who
wrote the card can tell. Every row starts ticked and shows the card it came from; an
unticked verb is not remembered, so it stays on offer.

- **Cards → conjugation:** importable cards (verb side in a pool, not yet owned in
  that pool) are surfaced on `/cards` (per-card badge + "add to conjugation" button,
  plus a batch "add all" button running the automatic scan) and during cards practice
  (`cards_practice.html`'s inline button, wired by
  `static/js/cards_practice_verb_add.js`). The per-card paths POST to the existing
  `POST /api/verbs` with the detected `lang` (carried in `data-verb-lang`
  attributes); the batch button reads the checklist from
  `GET /api/verbs/import-from-cards` and sends the ticked rows to
  `POST /api/verbs/import-from-cards`, which the `/<lang>/conjugate` page calls with
  a `lang` filter so it only imports its own language's verbs.
- **Conjugation → cards:** verbs missing from the deck (`_verbs_missing_from_cards`)
  are offered on `/<lang>/conjugate` via a walk-through modal that prompts for a
  translation per verb and creates each card with the existing `POST /api/cards`.

Detection helpers live in `app.py` (`_card_scan_order`, `_card_verb_match`,
`_importable_card_verbs`, `_verbs_missing_from_cards`, `_importable_verb_for_card`);
the JS lives in `static/js/cards.js`, `static/js/conjugate.js` and
`static/js/verb_import_picker.js`.

## Tests

`tests/test_conjugate.py` covers the generic mechanics against Spanish: verb add /
validate-against-pool / reject-unknown, autocomplete, the practice flow + scoring,
the vosotros toggle, the validate API, the insights dashboard, the tenses never
practised +
`ConjugationStat` recording and its rolling score, and the prioritized drill's choice
of tense and person. `tests/test_conjugate_de.py` covers the German pool
(form spot-checks incl. separable verbs and modals) and everything
multi-language: `lang` scoping of the API endpoints, pool isolation, the missing
vosotros toggle, and per-language sessions/dashboards.
`tests/test_conjugate_it.py` covers the Italian pool (-isc- verbs, avere/essere
auxiliaries with plural agreement, the io-less imperative) and it-pool scoping.
`tests/test_conjugate_en.py` covers the English pool (the committed files matching
the generator, spelling rules, stative and modal gaps), accepted forms from both
ends (British variants right, American forms wrong), the five-slot hint table, "to
go" and -ize spellings as input, a selection with no questions refused at start, modal
prompts and hints, and the Learn pages (every form shown is in the pool, and no
translation changes one).
`tests/test_card_verb_sync.py` covers the index-card ↔ conjugation sync
(detection incl. language, English staying out of the automatic scan unless the
session is learning it, import-from-cards and its checklist, page/practice exposure,
additive-only deletes). Run:

```bash
uv run pytest tests/test_conjugate.py tests/test_conjugate_it.py tests/test_conjugate_de.py tests/test_conjugate_en.py tests/test_card_verb_sync.py
```

## Questions?

Check `conjugation_config.py`, `languages/conjugation_loader.py`, and the
generators in `tools/` for reference, or contact the maintainer.
