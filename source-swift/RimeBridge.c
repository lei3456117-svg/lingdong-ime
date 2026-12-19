/* RimeBridge.c — production bridge over librime for LingdongInputMethod.
 *
 * Public API is unchanged (see RimeBridge.h); the Swift side is untouched.
 *
 * Two layers live here:
 *
 *  1. Display order. Rime keeps its own native page order. This file hands out
 *     a permuted *copy* of that page and drives Rime's real highlight API so
 *     the item drawn as selected is the one the engine commits for
 *     space / return. Digits name display slots and are resolved back to
 *     page-local indexes. Up/Down walk the display order, and Down on the last
 *     slot pages forward through the engine. When nothing is reordered every
 *     path is the identity: candidates, highlight, digits, arrows and commits
 *     are exactly what the previous bridge produced.
 *
 *  2. Gradual per-code memory. One remembered candidate per input code; each
 *     confirmed commit of a *complete* code moves it up a fixed step (2 slots,
 *     never straight to the head). Codes are stored and matched in canonical
 *     form — syllables' spaces and apostrophes dropped, so `jian mao` and
 *     `jianmao` share one entry and multi-syllable words are learned too. It is
 *     used only on page 1, only while the composition still holds the complete
 *     code (preedit and code equal once separators are dropped), only when that
 *     text appears exactly once on the page, and only when the whole
 *     composition was consumed. Everything else neither learns nor reorders.
 *
 *     The displayed slot is min(Rime's own rank, the memory target): memory only
 *     ever *adds* a promotion, it never pushes a word behind where librime's own
 *     userdb learning already put it ("跟着 Rime 走"). A memory target can only
 *     move towards the head, never back.
 *
 *     The table is persisted as `progressive_rank.txt` inside the user data
 *     dir the caller passed in (never HOME), written with temp-file + rename,
 *     and a missing / truncated / garbage file is treated as an empty table.
 *     Older files (plain codes, or lines whose code still carries syllable
 *     separators) keep loading: the code field is canonicalised on read.
 *
 * librime's own userdb learning is untouched; this layer only decides where a
 * remembered candidate is *drawn* and keeps the engine's highlight there.
 */
#include "RimeBridge.h"
#include <rime_api.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define CAND_MAX      10          /* Swift caches at most 10 candidates       */
#define TEXT_MAX      256
#define CODE_MAX      64
#define MEM_MAX       64          /* remembered codes, oldest evicted         */
#define MEM_STEP      2           /* slots moved up per confirmed use         */
#define MEM_FILE      "progressive_rank.txt"
#define MEM_TMP       "progressive_rank.txt.tmp"
#define MEM_HEADER    "# lingdong progressive rank v1"
#define USER_DIR_MAX  1024
#define MEM_FILE_MAX  (256 * 1024)

static RimeApi* g_api = NULL;
static RimeSessionId g_session = 0;
static char g_commit_buf[1024] = {0};
static char g_preedit_buf[1024] = {0};
static char g_cand_buf[CAND_MAX][TEXT_MAX] = {{0}};
static int g_cand_count = 0;
static int g_highlighted_index = 0;

/* Display index -> Rime page-local index. Identity when no reorder happened. */
static int g_native_of[CAND_MAX];
static int g_reordered = 0;
static int g_page_no = 0;
static char g_raw_input[CODE_MAX] = {0};
static char g_user_dir[USER_DIR_MAX] = {0};

typedef struct {
    char code[CODE_MAX];
    char text[TEXT_MAX];
    int pos;
    unsigned long stamp;          /* larger = more recently confirmed */
} RankEntry;

static RankEntry g_mem[MEM_MAX];
static int g_mem_count = 0;
static unsigned long g_mem_clock = 0;

/* Pre-key fingerprint, captured before a key/selection can commit, so a commit
 * can be attributed to the slot the user actually saw. */
typedef struct {
    int valid;
    char code[CODE_MAX];
    char text[CAND_MAX][TEXT_MAX];
    int count;
} PreState;

static PreState g_pre;

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

static void copy_str(char* dst, size_t cap, const char* src) {
    if (!dst || cap == 0) return;
    if (!src) { dst[0] = '\0'; return; }
    size_t len = strlen(src);
    if (len >= cap) len = cap - 1;
    memcpy(dst, src, len);
    dst[len] = '\0';
}

/* Values must survive the line-oriented file format: anything carrying a tab,
 * newline or control byte is not remembered at all. */
static bool text_storable(const char* s) {
    if (!s || !s[0]) return false;
    size_t len = strlen(s);
    if (len >= TEXT_MAX) return false;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x20 || c == 0x7f) return false;
    }
    return true;
}

/* Canonical (compact) form of an input code. Rime spells syllable boundaries as
 * spaces or apostrophes (`jian mao`, `jian'mao`); the code itself is the plain
 * keystroke run (`jianmao`). Both name the same memory entry. */
static bool canon_code(char* dst, size_t cap, const char* src) {
    if (!dst || cap == 0) return false;
    dst[0] = '\0';
    if (!src) return false;
    size_t n = 0;
    for (const char* p = src; *p; p++) {
        if (*p == ' ' || *p == '\'') continue;
        if (n + 1 >= cap) return false;
        dst[n++] = *p;
    }
    dst[n] = '\0';
    return n > 0;
}

/* A real code is a run of printable ASCII keystrokes. A damaged file line or the
 * leftover preedit of a partial selection carries UTF-8 and is never a code. */
static bool code_storable(const char* s) {
    char tmp[CODE_MAX];
    if (!canon_code(tmp, sizeof tmp, s)) return false;
    for (const unsigned char* p = (const unsigned char*)tmp; *p; p++)
        if (*p < 0x21 || *p > 0x7e) return false;
    return true;
}

/* True when both strings name the same code once separators are dropped. */
static bool codes_equal(const char* a, const char* b) {
    if (!a || !b) return false;
    for (;;) {
        while (*a == ' ' || *a == '\'') a++;
        while (*b == ' ' || *b == '\'') b++;
        if (*a != *b) return false;
        if (!*a) return true;
        a++;
        b++;
    }
}

static void reset_display_state(void) {
    g_preedit_buf[0] = '\0';
    g_cand_count = 0;
    g_highlighted_index = 0;
    g_reordered = 0;
    g_page_no = 0;
    g_raw_input[0] = '\0';
    for (int i = 0; i < CAND_MAX; i++) g_cand_buf[i][0] = '\0';
    for (int i = 0; i < CAND_MAX; i++) g_native_of[i] = i;
    g_pre.valid = 0;
}

/* ------------------------------------------------------------------ */
/* persisted per-code memory                                           */
/* ------------------------------------------------------------------ */

static RankEntry* find_mem(const char* code) {
    if (!code || !code[0]) return NULL;
    for (int i = 0; i < g_mem_count; i++)
        if (g_mem[i].code[0] && strcmp(g_mem[i].code, code) == 0) return &g_mem[i];
    return NULL;
}

static RankEntry* claim_mem(const char* code) {
    RankEntry* e = find_mem(code);
    if (e) return e;
    if (g_mem_count < MEM_MAX) {
        e = &g_mem[g_mem_count++];
    } else {
        e = &g_mem[0];
        for (int i = 1; i < MEM_MAX; i++)
            if (g_mem[i].stamp < e->stamp) e = &g_mem[i];
    }
    memset(e, 0, sizeof *e);
    copy_str(e->code, sizeof e->code, code);
    return e;
}

static const char* mem_path(void) {
    static char path[USER_DIR_MAX + 32];
    if (!g_user_dir[0]) return NULL;
    snprintf(path, sizeof path, "%s/%s", g_user_dir, MEM_FILE);
    return path;
}

/* Whole table is tiny (<= 64 entries); build it in memory, write a temp file,
 * fsync, then rename over the real name. Any failure leaves input unaffected. */
static void save_memory(void) {
    if (!g_user_dir[0]) return;
    char path[USER_DIR_MAX + 32];
    char tmp[USER_DIR_MAX + 40];
    snprintf(path, sizeof path, "%s/%s", g_user_dir, MEM_FILE);
    snprintf(tmp, sizeof tmp, "%s/%s", g_user_dir, MEM_TMP);

    const size_t cap = MEM_MAX * (CODE_MAX + TEXT_MAX + 24) + 128;
    char* buf = (char*)malloc(cap);
    if (!buf) return;
    size_t used = 0;

    int wrote = snprintf(buf, cap, "%s\n", MEM_HEADER);
    if (wrote < 0 || (size_t)wrote >= cap) { free(buf); return; }
    used = (size_t)wrote;
    for (int i = 0; i < g_mem_count; i++) {
        if (!g_mem[i].code[0] || !g_mem[i].text[0]) continue;
        wrote = snprintf(buf + used, cap - used, "%s\t%d\t%s\n",
                         g_mem[i].code, g_mem[i].pos, g_mem[i].text);
        if (wrote < 0 || (size_t)wrote >= cap - used) { free(buf); return; }
        used += (size_t)wrote;
    }

    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) { free(buf); return; }   /* unwritable dir: keep memory in RAM */
    size_t off = 0;
    while (off < used) {
        ssize_t w = write(fd, buf + off, used - off);
        if (w < 0 && errno == EINTR) continue;
        if (w <= 0) {
            close(fd);
            unlink(tmp);
            free(buf);
            return;
        }
        off += (size_t)w;
    }
    fsync(fd);                            /* best effort; rename stays atomic */
    close(fd);
    free(buf);
    if (rename(tmp, path) != 0) unlink(tmp);
}

/* "<code>\t<pos>\t<text>" — anything else is rejected. The code field is stored
 * in canonical form, so a legacy or hand-edited line that still carries syllable
 * separators (`jian mao`) keeps matching the compact keystrokes. */
static bool parse_line(const char* line, size_t len, char* code, size_t code_cap,
                       int* pos, char* text, size_t text_cap) {
    if (len == 0 || line[0] == '#') return false;
    if (memchr(line, '\0', len) != NULL) return false;   /* binary garbage */

    const char* t1 = (const char*)memchr(line, '\t', len);
    if (!t1) return false;
    const char* t2 = (const char*)memchr(t1 + 1, '\t',
                                         (size_t)((line + len) - (t1 + 1)));
    if (!t2) return false;
    if (memchr(t2 + 1, '\t', (size_t)((line + len) - (t2 + 1))) != NULL) return false;

    size_t code_len = (size_t)(t1 - line);
    size_t pos_len = (size_t)(t2 - (t1 + 1));
    size_t text_len = (size_t)((line + len) - (t2 + 1));
    if (code_len == 0 || code_len >= CODE_MAX * 2) return false;
    if (pos_len == 0 || pos_len > 3) return false;
    if (text_len == 0 || text_len >= text_cap) return false;

    int value = 0;
    for (size_t i = 0; i < pos_len; i++) {
        char c = t1[1 + i];
        if (c < '0' || c > '9') return false;
        value = value * 10 + (c - '0');
    }
    if (value < 0 || value >= CAND_MAX) return false;

    char codefield[CODE_MAX * 2];
    memcpy(codefield, line, code_len);
    codefield[code_len] = '\0';
    if (!canon_code(code, code_cap, codefield) || !code_storable(code)) return false;
    memcpy(text, t2 + 1, text_len);
    text[text_len] = '\0';
    if (!text_storable(text)) return false;
    *pos = value;
    return true;
}

static void load_memory(void) {
    g_mem_count = 0;
    g_mem_clock = 0;
    memset(g_mem, 0, sizeof g_mem);

    const char* path = mem_path();
    if (!path) return;
    int fd = open(path, O_RDONLY);
    if (fd < 0) return;                  /* missing file: empty table */

    char* buf = (char*)malloc(MEM_FILE_MAX + 1);
    if (!buf) { close(fd); return; }
    size_t used = 0;
    while (used < MEM_FILE_MAX) {
        ssize_t r = read(fd, buf + used, MEM_FILE_MAX - used);
        if (r < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (r == 0) break;
        used += (size_t)r;
    }
    close(fd);

    size_t start = 0;
    while (start < used && g_mem_count < MEM_MAX) {
        const char* nl = (const char*)memchr(buf + start, '\n', used - start);
        if (!nl) break;                  /* truncated tail: ignored */
        size_t len = (size_t)(nl - (buf + start));
        char code[CODE_MAX];
        char text[TEXT_MAX];
        int pos = 0;
        if (parse_line(buf + start, len, code, sizeof code, &pos, text, sizeof text)) {
            if (!find_mem(code)) {       /* first entry per code wins */
                RankEntry* e = &g_mem[g_mem_count++];
                memset(e, 0, sizeof *e);
                copy_str(e->code, sizeof e->code, code);
                copy_str(e->text, sizeof e->text, text);
                e->pos = pos;
                e->stamp = ++g_mem_clock;
            }
        }
        start += len + 1;
    }
    free(buf);
}

/* Remember `text` for `code`, stepping up from the slot the user confirmed.
 * The step is monotone: an entry can only move towards the head, never back —
 * the displayed position is min(Rime's own rank, this target), so a stale or
 * worse target can never undo what Rime itself learned. */
static void learn(const char* code, const char* text, int from_slot) {
    char key[CODE_MAX];
    if (!code_storable(code) || !canon_code(key, sizeof key, code) ||
        !text_storable(text)) return;
    if (from_slot < 0) return;
    int pos = from_slot > MEM_STEP ? from_slot - MEM_STEP : 0;
    RankEntry* e = find_mem(key);
    if (!e) {
        if (pos <= 0) return;            /* already at the head: nothing to pin */
        e = claim_mem(key);
        copy_str(e->text, sizeof e->text, text);
    } else {
        if (strcmp(e->text, text) == 0 && e->pos < pos) pos = e->pos;  /* never push back */
        copy_str(e->text, sizeof e->text, text);
    }
    e->pos = pos;
    e->stamp = ++g_mem_clock;
    save_memory();
}

/* ------------------------------------------------------------------ */
/* session / context                                                   */
/* ------------------------------------------------------------------ */

static void ensure_session(void) {
    if (!g_api) return;
    if (g_session == 0 || !g_api->find_session(g_session)) {
        g_session = g_api->create_session();
        /* A fresh session has no composition; never let a stale mapping or a
         * half-captured fingerprint leak into it. */
        reset_display_state();
    }
}

/* Snapshot the display order that is on screen right now. A commit that
 * follows is attributed to the slot the user saw, not to a re-derived one. */
static void capture_pre(void) {
    g_pre.valid = 0;
    if (g_cand_count <= 0 || g_page_no != 0) return;
    if (!g_raw_input[0] || !g_preedit_buf[0]) return;
    /* The preedit spells out syllable boundaries (`jian mao`) while the code
     * holds the plain keystrokes (`jianmao`); compare them canonically. A
     * partial selection leaves Chinese in the preedit, which never matches. */
    if (!codes_equal(g_preedit_buf, g_raw_input)) return;
    g_pre.valid = 1;
    copy_str(g_pre.code, sizeof g_pre.code, g_raw_input);
    g_pre.count = g_cand_count;
    for (int i = 0; i < g_cand_count; i++)
        copy_str(g_pre.text[i], sizeof g_pre.text[i], g_cand_buf[i]);
}

/* Learn only when the commit consumed the whole code and the committed text
 * names exactly one slot of the page that was on screen before the key. */
static void maybe_learn_from_commit(void) {
    if (!g_pre.valid) return;
    if (!g_commit_buf[0]) return;
    if (g_cand_count != 0 || g_preedit_buf[0] != '\0') return;  /* not a full commit */
    int slot = -1, dups = 0;
    for (int i = 0; i < g_pre.count; i++) {
        if (strcmp(g_pre.text[i], g_commit_buf) == 0) {
            if (slot < 0) slot = i;
            dups++;
        }
    }
    g_pre.valid = 0;
    if (dups != 1 || slot < 0) return;
    learn(g_pre.code, g_commit_buf, slot);
}

/* Read the engine page, build the display permutation, and keep the engine's
 * own highlight on the slot that is drawn as selected. */
static void update_context_cache(void) {
    if (!g_api || g_session == 0) return;

    g_preedit_buf[0] = '\0';
    g_cand_count = 0;
    g_highlighted_index = 0;
    g_reordered = 0;
    g_page_no = 0;
    g_raw_input[0] = '\0';
    for (int i = 0; i < CAND_MAX; i++) g_cand_buf[i][0] = '\0';

    RIME_STRUCT(RimeContext, ctx);
    if (!g_api->get_context(g_session, &ctx)) {
        for (int i = 0; i < CAND_MAX; i++) g_native_of[i] = i;
        return;
    }

    int total = (int)ctx.menu.num_candidates;
    if (total < 0) total = 0;
    int n = total > CAND_MAX ? CAND_MAX : total;
    int rime_h = (int)ctx.menu.highlighted_candidate_index;
    int page_no = (int)ctx.menu.page_no;
    int fully_visible = (total == n);

    char disp[CAND_MAX][TEXT_MAX];
    int nat[CAND_MAX];
    memset(disp, 0, sizeof disp);
    for (int i = 0; i < CAND_MAX; i++) nat[i] = i;

    if (ctx.composition.preedit)
        copy_str(g_preedit_buf, sizeof g_preedit_buf, ctx.composition.preedit);
    for (int i = 0; i < n; i++) {
        if (ctx.menu.candidates && ctx.menu.candidates[i].text)
            copy_str(disp[i], sizeof disp[i], ctx.menu.candidates[i].text);
    }
    g_api->free_context(&ctx);

    copy_str(g_raw_input, sizeof g_raw_input, "");
    {
        /* The code is the plain keystroke run: strip the syllable separators the
         * preedit exposes, so `jian mao` and `jianmao` share one memory entry. */
        char canon[CODE_MAX];
        if (canon_code(canon, sizeof canon, g_api->get_input(g_session)) &&
            code_storable(canon))
            copy_str(g_raw_input, sizeof g_raw_input, canon);
    }

    /* Reorder only where the whole page is visible (a truncated cache cannot be
     * permuted without pushing items out of view), on page 1, and only for the
     * complete code that produced the composition. A partial selection leaves
     * preedit != raw, so the leftover page keeps its native order. */
    int pinned = -1;
    int permuted = 0;   /* display order differs from the engine's page order */
    if (fully_visible && n > 0 && page_no == 0 && g_preedit_buf[0] && g_raw_input[0] &&
        codes_equal(g_preedit_buf, g_raw_input) &&
        RIME_API_AVAILABLE(g_api, highlight_candidate_on_current_page)) {
        RankEntry* m = find_mem(g_raw_input);
        if (m && m->text[0] && m->pos >= 0) {
            int from = -1, dups = 0;
            for (int i = 0; i < n; i++) {
                if (strcmp(disp[i], m->text) == 0) {
                    if (from < 0) from = i;
                    dups++;
                }
            }
            /* A repeated text cannot be told apart after the commit, so it is
             * neither moved nor learned. */
            if (dups == 1 && from >= 0) {
                char saved[CAND_MAX][TEXT_MAX];
                int saved_nat[CAND_MAX];
                /* 跟随 Rime：展示位取 min(Rime 原生位, 记忆目标位)。记忆只能把词往前提，
                 * Rime 自己已经提到更前（甚至首位）时保持原生位置，绝不压后。 */
                int target = m->pos < from ? m->pos : from;
                if (target < 0) target = 0;
                if (target != from) {
                    char moved[TEXT_MAX];
                    int moved_native;
                    memcpy(saved, disp, sizeof saved);
                    memcpy(saved_nat, nat, sizeof saved_nat);
                    memcpy(moved, disp[from], sizeof moved);
                    moved_native = nat[from];
                    if (from > target) {
                        for (int j = from; j > target; j--) {
                            memcpy(disp[j], disp[j - 1], sizeof disp[j]);
                            nat[j] = nat[j - 1];
                        }
                    } else {
                        for (int j = from; j < target; j++) {
                            memcpy(disp[j], disp[j + 1], sizeof disp[j]);
                            nat[j] = nat[j + 1];
                        }
                    }
                    memcpy(disp[target], moved, sizeof moved);
                    nat[target] = moved_native;

                    /* 记忆只是把常用词往前提，不改变"空格上屏当前高亮项"这条既有规则。
                     * Rime 的高亮可能还停在上一次提交的位置（陈旧索引），所以重排后把它
                     * 归一到新的显示首位；引擎若拒绝，就整份撤销，绝不让显示与提交分叉。 */
                    if (nat[0] == rime_h ||
                        g_api->highlight_candidate_on_current_page(g_session, (size_t)nat[0])) {
                        pinned = 0;
                        permuted = 1;
                    } else {
                        memcpy(disp, saved, sizeof disp);   /* revert the permutation */
                        memcpy(nat, saved_nat, sizeof nat);
                    }
                }
            }
        }
    }

    for (int i = 0; i < CAND_MAX; i++) {
        if (i < n) {
            copy_str(g_cand_buf[i], sizeof g_cand_buf[i], disp[i]);
            g_native_of[i] = nat[i];
        } else {
            g_cand_buf[i][0] = '\0';
            g_native_of[i] = i;
        }
    }
    g_reordered = permuted;
    /* When nothing is reordered the highlight is Rime's value, untouched, so
     * callers see exactly what the previous bridge reported. */
    g_highlighted_index = (pinned >= 0) ? pinned : rime_h;
    g_cand_count = n;
    g_page_no = page_no;
}

/* ------------------------------------------------------------------ */
/* commit paths                                                        */
/* ------------------------------------------------------------------ */

static void read_commit(void) {
    g_commit_buf[0] = '\0';
    RIME_STRUCT(RimeCommit, commit);
    if (g_api->get_commit(g_session, &commit)) {
        if (commit.text) copy_str(g_commit_buf, sizeof g_commit_buf, commit.text);
        g_api->free_commit(&commit);
    }
}

/* Commit the candidate drawn in display slot `slot`. */
static bool select_display_slot(int slot) {
    if (!g_api || g_session == 0 || slot < 0 || slot >= g_cand_count) return false;
    if (!RIME_API_AVAILABLE(g_api, select_candidate_on_current_page)) return false;
    capture_pre();
    Bool res = g_api->select_candidate_on_current_page(g_session, (size_t)g_native_of[slot]);
    g_commit_buf[0] = '\0';
    read_commit();
    update_context_cache();
    maybe_learn_from_commit();
    return (res == True);
}

/* ------------------------------------------------------------------ */
/* public API (unchanged signatures)                                   */
/* ------------------------------------------------------------------ */

bool rime_bridge_init(const char* shared_dir, const char* user_dir, const char* build_dir) {
    g_api = rime_get_api();
    if (!g_api) {
        fprintf(stderr, "[RimeBridge] Error: Failed to acquire RimeApi\n");
        return false;
    }

    RIME_STRUCT(RimeTraits, traits);
    traits.shared_data_dir = shared_dir;
    traits.user_data_dir = user_dir;
    traits.prebuilt_data_dir = build_dir;
    traits.app_name = "rime.lingdong";
    traits.min_log_level = 2; // ERROR only
    traits.log_dir = "";      // No disk file logging for max throughput

    g_api->setup(&traits);
    g_api->initialize(&traits);
    g_api->start_maintenance(False);
    g_api->join_maintenance_thread();

    copy_str(g_user_dir, sizeof g_user_dir, user_dir);
    g_session = 0;
    reset_display_state();
    load_memory();                 /* missing / damaged file => empty table */
    ensure_session();

    fprintf(stderr, "[RimeBridge] Initialized successfully with session %lu\n",
            (unsigned long)g_session);
    return (g_session != 0);
}

bool rime_bridge_process_key(int keycode, int mask) {
    if (!g_api) return false;
    ensure_session();

    // Clear last commit buffer before processing new key
    g_commit_buf[0] = '\0';
    capture_pre();

    /* Display order is the single source of truth only while a permutation is
     * active; otherwise every key keeps its original path. */
    if (g_reordered && g_cand_count > 0 && mask == 0) {
        if (keycode == 0xff54 || keycode == 0xff52) {      /* Down / Up */
            int step = (keycode == 0xff54) ? 1 : -1;
            int target = g_highlighted_index + step;
            if (target >= 0 && target < g_cand_count) {
                if (g_api->highlight_candidate_on_current_page(g_session,
                                                               (size_t)g_native_of[target])) {
                    g_highlighted_index = target;
                }
                return true;          /* never fall back to native order here */
            }
            if (step < 0) return true;  /* top of the page: native Up is a no-op */
            /* Past the last slot: page forward through the engine, like the
             * native selector does at the end of a page. */
            if (RIME_API_AVAILABLE(g_api, change_page) && g_api->change_page(g_session, False)) {
                update_context_cache();
            }
            return true;
        }
        if (keycode >= '1' && keycode <= '9') {
            int slot = keycode - '1';
            if (slot < g_cand_count) return select_display_slot(slot);
        } else if (keycode == '0' && g_cand_count >= 10) {
            return select_display_slot(9);
        }
    }

    Bool handled = g_api->process_key(g_session, keycode, mask);

    // Check if a commit was generated
    read_commit();

    // Update preedit and candidates
    update_context_cache();
    maybe_learn_from_commit();
    return (handled == True);
}

bool rime_bridge_is_composing(void) {
    return (g_preedit_buf[0] != '\0' || g_cand_count > 0);
}

const char* rime_bridge_get_preedit(void) {
    return (g_preedit_buf[0] != '\0') ? g_preedit_buf : NULL;
}

const char* rime_bridge_get_commit(void) {
    return (g_commit_buf[0] != '\0') ? g_commit_buf : NULL;
}

int rime_bridge_get_candidate_count(void) {
    return g_cand_count;
}

const char* rime_bridge_get_candidate(int index) {
    if (index >= 0 && index < g_cand_count) {
        return g_cand_buf[index];
    }
    return NULL;
}

int rime_bridge_get_highlighted_index(void) {
    return g_highlighted_index;
}

bool rime_bridge_select_candidate(int index) {
    /* The Swift side passes the index of the string inside the list it drew
     * (display order). Resolve it to Rime's page-local index. */
    return select_display_slot(index);
}

void rime_bridge_clear(void) {
    if (!g_api || g_session == 0) return;
    g_api->clear_composition(g_session);
    g_commit_buf[0] = '\0';
    reset_display_state();
}

void rime_bridge_sync_user_data(void) {
    if (!g_api) return;
    g_api->sync_user_data();
}

void rime_bridge_cleanup(void) {
    if (!g_api) return;
    if (g_session != 0) {
        g_api->destroy_session(g_session);
        g_session = 0;
    }
    g_api->finalize();
    g_api = NULL;
    reset_display_state();
    g_user_dir[0] = '\0';
    g_mem_count = 0;
    memset(g_mem, 0, sizeof g_mem);
}
