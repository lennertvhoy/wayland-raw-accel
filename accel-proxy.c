/*
 * accel-proxy: speed-dependent pointer gain below the compositor.
 *
 * Grabs the configured physical mice (EVIOCGRAB), shapes REL_X/REL_Y with a smooth,
 * capped gain curve and re-emits everything through a uinput clone. Because the change
 * happens upstream of libinput, raw-input games (Proton/XWayland) see the shaped motion;
 * a compositor-level accel profile cannot reach them.
 *
 * Fail-safe by construction: if this process dies for any reason the kernel releases the
 * grab and destroys the uinput clone, so the physical mouse returns to its normal path.
 *
 * Curve (hand speed v in cm/s at the configured DPI):
 *     x = max(0, v - offset) / ramp
 *     gain(v) = base * (1 + (cap - 1) * (1 - exp(-x^2)))
 * Flat (gain = base) up to `offset`, zero slope at the knee (no felt corner), saturating
 * at base*cap. Output speed v*gain(v) is strictly increasing, so a faster hand is never
 * slower on screen. Speed is a time-weighted moving average over `window_ms`.
 * Optional `x_point` lines give sideways movement (REL_X) its own table at the same speed; REL_Y keeps the main curve.
 *
 * In `mode = auto` the curve is active only while the Hyprland window with class
 * `focus_class` has focus; otherwise motion passes through unchanged.
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define MAX_DEV 8
#define NAME_LEN 128
#define VIRT_PREFIX "finals-accel: "
#define BATCH 64
#define NBITS(x) ((((x) - 1) / (sizeof(unsigned long) * 8)) + 1)
#define TEST_BIT(bit, arr) \
    (((arr)[(bit) / (sizeof(unsigned long) * 8)] >> ((bit) % (sizeof(unsigned long) * 8))) & 1UL)

enum { MODE_AUTO, MODE_ALWAYS, MODE_OFF };
enum { CURVE_CLASSIC, CURVE_SYNC, CURVE_TABLE };
enum { MAX_POINTS = 24 };
enum { AGE_BUCKETS = 7 };
static const double age_edges_us[AGE_BUCKETS - 1] = {50, 100, 250, 500, 1000, 2000};
/* Hand-speed histogram (cm/s) used to choose the pivot from the player's own movement. */
enum { SPD_BUCKETS = 20, LEN_BUCKETS = 16 };
static const double len_edges_cm[LEN_BUCKETS - 1] = {0.5, 1, 2, 3, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 60};
/* Recoil steadiness recorder: the vertical gain actually applied, per vertical direction (up, down) and vertical-speed band. */
#define VG_BANDS 6
#define VG_BUCKETS 10
static const double vg_band_edges[VG_BANDS - 1] = {2, 4, 6, 9, 13};
static const double vg_gain_edges[VG_BUCKETS - 1] = {0.73, 0.85, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0, 2.4};
static const double spd_edges[SPD_BUCKETS - 1] = {2, 4, 6, 8, 10, 13, 16, 20, 25, 30, 40, 50, 65, 80, 100, 130, 170, 220, 300};

struct dpi_override { char name[NAME_LEN]; double dpi; };

struct cfg {
    char devices[MAX_DEV][NAME_LEN];
    int ndev;
    struct dpi_override dpi_dev[MAX_DEV];
    int ndpi;
    double dpi, base, offset, ramp, cap, window;   /* dpi 0 = unset */
    double sync, motivity, gamma, smooth;
    int npoints;
    double pv[MAX_POINTS], pg[MAX_POINTS], pd[MAX_POINTS]; /* table curve: speed cm/s, gain, slope in ln-speed */
    int nxpoints;                                          /* sideways curve (x_point): replaces the curve for REL_X only; 0 = none */
    double xpv[MAX_POINTS], xpg[MAX_POINTS], xpd[MAX_POINTS];
    double y_follow, y_down_follow;                        /* 1 = vertical gain follows total hand speed; 0 = only the vertical component's own speed; the down one multiplies y_follow for downward movement only */
    double y_boost, y_up_boost, yb_from, yb_to, yu_from, yu_to; /* vertical-only extra gain, down (y_boost) and up (y_up_boost), each with its own ramp */
    double xl_boost, xl_from, xl_to, xr_boost, xr_from, xr_to;   /* horizontal extras: left (REL_X < 0) and right (REL_X > 0), each with its own ramp */
    int curve, mode;
    char focus_class[NAME_LEN];
    char stats_path[512];
};

/*
 * Single-direction runs and "lift-like" repeats. A run is consecutive same-direction motion on one axis with gaps under
 * RUN_GAP_MS; a real reversal ends it. A lift cannot be seen directly (a mouse in the air sends nothing), so it is
 * inferred: a run of at least 1.5 cm that ends while still fast (>= 35% of its peak speed, unlike a natural stop,
 * which decelerates) and is followed, after a silent gap of RUN_GAP_MS..LIFT_GAP_MS, by another run in the SAME
 * direction. Pushing back without lifting would show up as opposite motion instead, which is a reversal, not a lift.
 */
#define RUN_GAP_MS 40.0
#define LIFT_GAP_MS 500.0
struct runtrk {
    int sign;
    double len, peak, last_v, last_ms;       /* current run: counts, peak and last counts/ms, time of last frame */
    bool cand;
    int cand_sign;
    double cand_len, cand_ms;                /* the run that just ended abruptly, in cm */
    bool pend;
    double pend_len;                         /* a same-direction run started after such a gap; confirmed once it proves substantial */
};

struct dev {
    bool attached, mono, no_dpi;
    int fd, ufd;
    char path[64], name[NAME_LEN];
    double dpi, v, last_ms, rx, ry;
    bool have_last;
    int px, py;
    unsigned long long frames, in_counts, out_counts;
    double max_gain, min_gain, age_max_us;
    unsigned long long age_hist[AGE_BUCKETS];
    unsigned long long spd_frames[SPD_BUCKETS], spd_counts[SPD_BUCKETS], burst_hist[SPD_BUCKETS];
    unsigned long long ax_frames[SPD_BUCKETS], ay_frames[SPD_BUCKETS], dir_counts[4]; /* per-axis speed; left,right,up,down */
    double vx, vy;
    struct runtrk rt[2];                                    /* single-direction run tracker per axis: 0 = x, 1 = y */
    unsigned long long run_hist[2][LEN_BUCKETS], lift_hist[2][LEN_BUCKETS], lifts[2];
    /* per direction (0 left, 1 right, 2 up, 3 down): component speed over time, stroke peak speed, stroke length, lifts */
    unsigned long long dir_spd[4][SPD_BUCKETS], dir_peak[4][SPD_BUCKETS], dir_run[4][LEN_BUCKETS], dir_lift_len[4][LEN_BUCKETS], dir_lifts[4];
    unsigned long long vg_applied[2][VG_BANDS][VG_BUCKETS], vg_coupled[2][VG_BANDS][VG_BUCKETS]; /* [0] up, [1] down; coupled = what y_follow 1 would have given */
    double burst_peak, burst_last_ms;
    int burst_len;
};

struct state {
    struct cfg cfg;
    char cfg_path[512];
    struct dev devs[MAX_DEV];
    int hypr_fd;
    char hypr_buf[4096];
    size_t hypr_len;
    bool focused;
};

/*
 * Activity page: two 64-bit words in a tiny mmap'd file under $XDG_RUNTIME_DIR/finals-accel/activity that the
 * cursor guard polls. [0] = total absolute counts seen so far, [1] = CLOCK_MONOTONIC ns of the latest motion frame.
 * It costs two stores per frame (no syscall) and lets a separate process see "the mouse is moving" without ever
 * touching the input path.
 */
static volatile unsigned long long *g_activity;
static char g_activity_path[512];

static void activity_open(void)
{
    const char *rt = getenv("XDG_RUNTIME_DIR");
    if (!rt) return;
    char dir[480];
    snprintf(dir, sizeof dir, "%s/finals-accel", rt);
    mkdir(dir, 0700);
    snprintf(g_activity_path, sizeof g_activity_path, "%s/activity", dir);
    int fd = open(g_activity_path, O_RDWR | O_CREAT | O_CLOEXEC, 0600);
    if (fd < 0) return;
    if (ftruncate(fd, 4096) == 0) {
        void *m = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (m != MAP_FAILED) {
            g_activity = m;
            g_activity[0] = 0;
            g_activity[1] = 0;
        }
    }
    close(fd);
}

static void activity_note(unsigned long long counts)
{
    if (!g_activity) return;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    g_activity[0] += counts;
    g_activity[1] = (unsigned long long)ts.tv_sec * 1000000000ULL + (unsigned long long)ts.tv_nsec;
}

static void logf_(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

/* ---------------------------------------------------------------- config */

static void cfg_defaults(struct cfg *c)
{
    memset(c, 0, sizeof *c);
    c->dpi = 0; /* unset: a physical-speed curve is never applied with a guessed DPI */
    c->base = 1.0;
    c->curve = CURVE_CLASSIC;
    c->offset = 30;
    c->ramp = 40;
    c->cap = 1.5;
    c->sync = 35;
    c->motivity = 1.4;
    c->gamma = 1.0;
    c->smooth = 0.5;
    c->window = 5;
    c->y_follow = 1.0;
    c->y_down_follow = 1.0;
    c->y_boost = 1.0;
    c->y_up_boost = 1.0;
    c->yb_from = 12;
    c->yb_to = 45;
    c->yu_from = 12;
    c->yu_to = 45;
    c->xl_boost = c->xr_boost = 1.0;
    c->xl_from = c->xr_from = 12;
    c->xl_to = c->xr_to = 45;
    c->mode = MODE_AUTO;
    snprintf(c->focus_class, sizeof c->focus_class, "steam_app_2073850");
}

static char *trim(char *s)
{
    while (*s == ' ' || *s == '\t') s++;
    char *e = s + strlen(s);
    while (e > s && (e[-1] == ' ' || e[-1] == '\t' || e[-1] == '\n' || e[-1] == '\r')) *--e = 0;
    return s;
}

static bool parse_num(const char *key, const char *val, double lo, double hi, double *out)
{
    char *end;
    errno = 0;
    double d = strtod(val, &end);
    if (errno || end == val || *end || !isfinite(d) || d < lo || d > hi) {
        logf_("config: %s = %s is invalid (allowed %g..%g)", key, val, lo, hi);
        return false;
    }
    *out = d;
    return true;
}

/*
 * Table curve: gain at control-point speeds, interpolated with a monotone cubic Hermite spline (Fritsch-Carlson /
 * Butland weighting) in ln(speed). C1-smooth, never overshoots between points (so gain never dips if the points do
 * not), flat beyond the first and last point with zero slope at both ends so the tails join without a corner.
 */
static void spline_prepare(int n, const double *pv, const double *pg, double *pd)
{
    double h[MAX_POINTS], del[MAX_POINTS];
    for (int k = 0; k < n - 1; k++) {
        h[k] = log(pv[k + 1] / pv[k]);
        del[k] = (pg[k + 1] - pg[k]) / h[k];
    }
    pd[0] = pd[n - 1] = 0.0;
    for (int k = 1; k < n - 1; k++) {
        if (del[k - 1] * del[k] <= 0.0) pd[k] = 0.0;
        else {
            double w1 = 2.0 * h[k] + h[k - 1], w2 = h[k] + 2.0 * h[k - 1];
            pd[k] = (w1 + w2) / (w1 / del[k - 1] + w2 / del[k]);
        }
    }
}

static double spline_gain(int n, const double *pv, const double *pg, const double *pd, double cm_s)
{
    if (cm_s <= pv[0]) return pg[0];
    if (cm_s >= pv[n - 1]) return pg[n - 1];
    int k = 0;
    while (k < n - 2 && cm_s >= pv[k + 1]) k++;
    double x0 = log(pv[k]), h = log(pv[k + 1]) - x0, t = (log(cm_s) - x0) / h;
    double t2 = t * t, t3 = t2 * t;
    double h00 = 2 * t3 - 3 * t2 + 1, h10 = t3 - 2 * t2 + t, h01 = -2 * t3 + 3 * t2, h11 = t3 - t2;
    return h00 * pg[k] + h10 * h * pd[k] + h01 * pg[k + 1] + h11 * h * pd[k + 1];
}

static double table_gain(const struct cfg *c, double cm_s)
{
    return c->base * spline_gain(c->npoints, c->pv, c->pg, c->pd, cm_s);
}

/* Checks a point table (speeds strictly increasing, gains never decreasing) and prepares its spline. */
static int points_check(const char *key, int n, const double *pv, const double *pg, double *pd)
{
    for (int k = 1; k < n; k++) {
        if (pv[k] <= pv[k - 1]) { logf_("config: %s speeds must be strictly increasing", key); return -1; }
        if (pg[k] < pg[k - 1]) {
            logf_("config: %s gains must not decrease (a faster hand must never be slower on screen)", key);
            return -1;
        }
    }
    spline_prepare(n, pv, pg, pd);
    return 0;
}

static int cfg_load(const char *path, struct cfg *c)
{
    cfg_defaults(c);
    FILE *f = fopen(path, "r");
    if (!f) {
        logf_("config: cannot open %s: %s", path, strerror(errno));
        return -1;
    }
    char line[512];
    int lineno = 0, rc = 0;
    while (fgets(line, sizeof line, f)) {
        lineno++;
        char *hash = strchr(line, '#');
        if (hash) *hash = 0;
        char *s = trim(line);
        if (!*s) continue;
        char *eq = strchr(s, '=');
        if (!eq) { logf_("config:%d: expected key = value", lineno); rc = -1; continue; }
        *eq = 0;
        char *key = trim(s), *val = trim(eq + 1);
        bool ok = true;
        if (!strcmp(key, "device")) {
            if (c->ndev >= MAX_DEV || !*val || strlen(val) >= NAME_LEN) ok = false;
            else snprintf(c->devices[c->ndev++], NAME_LEN, "%s", val);
        } else if (!strcmp(key, "dpi")) ok = parse_num(key, val, 100, 32000, &c->dpi);
        else if (!strncmp(key, "dpi.", 4)) {
            double d;
            if (c->ndpi >= MAX_DEV || !key[4] || strlen(key + 4) >= NAME_LEN ||
                !parse_num(key, val, 100, 32000, &d)) ok = false;
            else {
                snprintf(c->dpi_dev[c->ndpi].name, NAME_LEN, "%s", key + 4);
                c->dpi_dev[c->ndpi++].dpi = d;
            }
        } else if (!strcmp(key, "base")) ok = parse_num(key, val, 0.2, 3.0, &c->base);
        else if (!strcmp(key, "offset_cm_s")) ok = parse_num(key, val, 0, 300, &c->offset);
        else if (!strcmp(key, "ramp_cm_s")) ok = parse_num(key, val, 1, 500, &c->ramp);
        else if (!strcmp(key, "cap")) ok = parse_num(key, val, 1.0, 4.0, &c->cap);
        else if (!strcmp(key, "window_ms")) ok = parse_num(key, val, 1, 50, &c->window);
        else if (!strcmp(key, "y_follow")) ok = parse_num(key, val, 0.0, 1.0, &c->y_follow);
        else if (!strcmp(key, "y_down_follow")) ok = parse_num(key, val, 0.0, 1.0, &c->y_down_follow);
        else if (!strcmp(key, "y_boost")) ok = parse_num(key, val, 0.5, 2.0, &c->y_boost);
        else if (!strcmp(key, "y_up_boost")) ok = parse_num(key, val, 0.5, 2.0, &c->y_up_boost);
        else if (!strcmp(key, "y_boost_from_cm_s")) ok = parse_num(key, val, 0.5, 200, &c->yb_from);
        else if (!strcmp(key, "y_boost_to_cm_s")) ok = parse_num(key, val, 1, 400, &c->yb_to);
        else if (!strcmp(key, "x_left_boost")) ok = parse_num(key, val, 0.5, 2.0, &c->xl_boost);
        else if (!strcmp(key, "x_left_from_cm_s")) ok = parse_num(key, val, 0.5, 200, &c->xl_from);
        else if (!strcmp(key, "x_left_to_cm_s")) ok = parse_num(key, val, 1, 400, &c->xl_to);
        else if (!strcmp(key, "x_right_boost")) ok = parse_num(key, val, 0.5, 2.0, &c->xr_boost);
        else if (!strcmp(key, "x_right_from_cm_s")) ok = parse_num(key, val, 0.5, 200, &c->xr_from);
        else if (!strcmp(key, "x_right_to_cm_s")) ok = parse_num(key, val, 1, 400, &c->xr_to);
        else if (!strcmp(key, "y_up_from_cm_s")) ok = parse_num(key, val, 0.5, 200, &c->yu_from);
        else if (!strcmp(key, "y_up_to_cm_s")) ok = parse_num(key, val, 1, 400, &c->yu_to);
        else if (!strcmp(key, "sync_cm_s")) ok = parse_num(key, val, 1, 500, &c->sync);
        else if (!strcmp(key, "motivity")) ok = parse_num(key, val, 1.0, 3.0, &c->motivity);
        else if (!strcmp(key, "gamma")) ok = parse_num(key, val, 0.2, 5.0, &c->gamma);
        else if (!strcmp(key, "smooth")) ok = parse_num(key, val, 0.0, 1.0, &c->smooth);
        else if (!strcmp(key, "point")) {
            double v, g;
            char extra;
            if (c->npoints >= MAX_POINTS || sscanf(val, "%lf %lf %c", &v, &g, &extra) != 2 || !isfinite(v) ||
                !isfinite(g) || v <= 0 || v > 1000 || g < 0.2 || g > 4.0) {
                logf_("config: point = '%s' must be '<cm/s> <gain>' (speed 0-1000, gain 0.2-4, at most %d points)",
                      val, MAX_POINTS);
                ok = false;
            } else {
                c->pv[c->npoints] = v;
                c->pg[c->npoints++] = g;
            }
        } else if (!strcmp(key, "x_point")) {
            /* Gain up to 8: the sideways table carries the whole sideways gain (the main table's flick end is divided by
             * the sideways boost, so sideways flicks sit above x4 of base). */
            double v, g;
            char extra;
            if (c->nxpoints >= MAX_POINTS || sscanf(val, "%lf %lf %c", &v, &g, &extra) != 2 || !isfinite(v) ||
                !isfinite(g) || v <= 0 || v > 1000 || g < 0.2 || g > 8.0) {
                logf_("config: x_point = '%s' must be '<cm/s> <gain>' (speed 0-1000, gain 0.2-8, at most %d points)",
                      val, MAX_POINTS);
                ok = false;
            } else {
                c->xpv[c->nxpoints] = v;
                c->xpg[c->nxpoints++] = g;
            }
        } else if (!strcmp(key, "curve")) {
            if (!strcmp(val, "classic")) c->curve = CURVE_CLASSIC;
            else if (!strcmp(val, "sync")) c->curve = CURVE_SYNC;
            else if (!strcmp(val, "table")) c->curve = CURVE_TABLE;
            else ok = false;
        } else if (!strcmp(key, "mode")) {
            if (!strcmp(val, "auto")) c->mode = MODE_AUTO;
            else if (!strcmp(val, "always")) c->mode = MODE_ALWAYS;
            else if (!strcmp(val, "off")) c->mode = MODE_OFF;
            else ok = false;
        } else if (!strcmp(key, "focus_class")) {
            if (!*val || strlen(val) >= NAME_LEN) ok = false;
            else snprintf(c->focus_class, sizeof c->focus_class, "%s", val);
        } else if (!strcmp(key, "stats_path")) {
            if (!*val || strlen(val) >= sizeof c->stats_path) ok = false;
            else snprintf(c->stats_path, sizeof c->stats_path, "%s", val);
        } else {
            logf_("config:%d: unknown key '%s'", lineno, key);
            ok = false;
        }
        if (!ok) { logf_("config:%d: rejected '%s'", lineno, key); rc = -1; }
    }
    fclose(f);
    if (!c->ndev) { logf_("config: at least one `device = <evdev name>` is required"); rc = -1; }
    if (c->yb_to <= c->yb_from) { logf_("config: y_boost_to_cm_s must be greater than y_boost_from_cm_s"); rc = -1; }
    if (c->yu_to <= c->yu_from) { logf_("config: y_up_to_cm_s must be greater than y_up_from_cm_s"); rc = -1; }
    if (c->xl_to <= c->xl_from) { logf_("config: x_left_to_cm_s must be greater than x_left_from_cm_s"); rc = -1; }
    if (c->xr_to <= c->xr_from) { logf_("config: x_right_to_cm_s must be greater than x_right_from_cm_s"); rc = -1; }
    if (c->curve == CURVE_TABLE) {
        if (c->npoints < 2) { logf_("config: curve = table needs at least two `point = <cm/s> <gain>` lines"); rc = -1; }
        else if (points_check("table", c->npoints, c->pv, c->pg, c->pd) != 0) rc = -1;
    }
    if (c->nxpoints == 1) { logf_("config: a sideways curve needs at least two `x_point = <cm/s> <gain>` lines"); rc = -1; }
    else if (c->nxpoints > 1 && points_check("x_point", c->nxpoints, c->xpv, c->xpg, c->xpd) != 0) rc = -1;
    return rc;
}

/* ----------------------------------------------------------------- curve */

static double cm_per_s(double counts_per_ms, double dpi) { return counts_per_ms * 1000.0 * 2.54 / dpi; }

/*
 * sync: sensitivity pivots around `sync` cm/s (gain = base there), falling toward base/motivity for
 * slower hand speeds and rising toward base*motivity for faster ones, symmetric in log speed:
 *     gain = base * motivity ^ tanh(gamma * ln(v / sync) / (2 * smooth))
 * smooth 0.5 is a plain tanh, smaller is a sharper step, 0 is a hard switch. Same family and
 * parametrisation as Raw Accel's Synchronous mode ("motivity"); not claimed to be bit-identical.
 */
static double curve_gain(const struct cfg *c, double cm_s)
{
    if (c->curve == CURVE_TABLE) return table_gain(c, cm_s);
    if (c->curve == CURVE_SYNC) {
        if (cm_s <= 0.0) return c->base / c->motivity;
        double x = c->gamma * log(cm_s / c->sync);
        double s = c->smooth <= 0.0 ? (x > 0 ? 1.0 : x < 0 ? -1.0 : 0.0) : tanh(x / (2.0 * c->smooth));
        return c->base * pow(c->motivity, s);
    }
    double x = (cm_s - c->offset) / c->ramp;
    if (x <= 0.0) return c->base;
    return c->base * (1.0 + (c->cap - 1.0) * (1.0 - exp(-x * x)));
}

static double dpi_for(const struct cfg *c, const char *name)
{
    for (int i = 0; i < c->ndpi; i++)
        if (!strcmp(c->dpi_dev[i].name, name)) return c->dpi_dev[i].dpi;
    return c->dpi;
}

/* ------------------------------------------------------- motion shaping */

/*
 * Vertical-only extra gain. Pushing the mouse forward/back with the wrist is far slower and shorter than sweeping
 * sideways (measured: 90% of vertical movement under about 6 cm/s versus about 25 for horizontal), so a curve keyed on
 * total speed leaves vertical movement on its floor. The extra therefore reads the vertical component's own speed vy
 * and ramps in smoothly (smoothstep in ln-speed, C1) from 1.0 at the ramp start to the boost at the ramp end.
 * Down (REL_Y > 0, usually the recoil pull) and up (REL_Y < 0, mouse pushed forward) are independent: each has its
 * own boost and its own ramp, so the recoil band can stay flat while upward aiming gets help early.
 */
static double ramp_s(double v, double from, double to)
{
    if (v >= to) return 1.0;
    if (v <= from) return 0.0;
    double u = log(v / from) / log(to / from);
    return u * u * (3.0 - 2.0 * u);
}

static double horizontal_extra(const struct cfg *c, double vx_cm_s, int px)
{
    if (px == 0) return 1.0;
    if (px < 0) return 1.0 + (c->xl_boost - 1.0) * ramp_s(vx_cm_s, c->xl_from, c->xl_to);
    return 1.0 + (c->xr_boost - 1.0) * ramp_s(vx_cm_s, c->xr_from, c->xr_to);
}

/*
 * Sideways gain. With `x_point` lines the horizontal component reads its own table (same spline, times base, at the same total
 * hand speed as the main curve) instead of the main curve, so the sideways shape can be designed alone while the vertical keeps
 * the main curve; the left/right extras still multiply on top. g is the main curve's gain at total speed cm.
 */
static double horizontal_gain(const struct cfg *c, double g, double cm, double vx_cm_s, int px)
{
    double base = c->nxpoints ? c->base * spline_gain(c->nxpoints, c->xpv, c->xpg, c->xpd, cm) : g;
    return base * horizontal_extra(c, vx_cm_s, px);
}

static double vertical_extra(const struct cfg *c, double vy_cm_s, int py)
{
    if (py == 0) return 1.0;
    if (py > 0) return 1.0 + (c->y_boost - 1.0) * ramp_s(vy_cm_s, c->yb_from, c->yb_to);
    return 1.0 + (c->y_up_boost - 1.0) * ramp_s(vy_cm_s, c->yu_from, c->yu_to);
}

static int spd_bucket(double cm_s);

static int vg_band(double cm_s)
{
    int b = 0;
    while (b < VG_BANDS - 1 && cm_s >= vg_band_edges[b]) b++;
    return b;
}

static int vg_bucket(double g)
{
    int b = 0;
    while (b < VG_BUCKETS - 1 && g >= vg_gain_edges[b]) b++;
    return b;
}

/* Base gain for the vertical component. y_follow < 1 shrinks the speed the curve sees by how much of the total speed is
 * horizontal, so a slow downward pull keeps its own gain while the hand sweeps sideways; y_follow 1 is the plain total speed. */
static double vertical_base_gain(const struct cfg *c, double g, double cm, double vx_cm, double vy_cm, int py)
{
    double follow = py > 0 ? c->y_follow * c->y_down_follow : c->y_follow;   /* py > 0 is downward */
    if (follow >= 1.0) return g;
    double den = hypot(vx_cm, vy_cm);
    if (den <= 0.0) return g;
    return curve_gain(c, cm * hypot(vy_cm, follow * vx_cm) / den);
}

static int dir_idx(int axis, int sign)
{
    return axis == 0 ? (sign < 0 ? 0 : 1) : (sign < 0 ? 2 : 3);
}

static int len_bucket(double cm)
{
    int b = 0;
    while (b < LEN_BUCKETS - 1 && cm >= len_edges_cm[b]) b++;
    return b;
}

static void run_close(struct dev *d, int a)
{
    struct runtrk *r = &d->rt[a];
    double cm = r->len * 2.54 / d->dpi;
    if (r->pend && cm >= 0.5) {                                     /* the follow-up stroke is real: count the lift */
        int di = dir_idx(a, r->sign);
        d->lifts[a]++;
        d->lift_hist[a][len_bucket(r->pend_len)]++;
        d->dir_lifts[di]++;
        d->dir_lift_len[di][len_bucket(r->pend_len)]++;
    }
    r->pend = false;
    if (cm >= 0.5) {
        /* A substantial run decides whether a lift may have followed it. A few stray counts (a mouse landing after a
         * lift sends some) are noise: they do not erase an existing candidate. */
        d->run_hist[a][len_bucket(cm)]++;
        d->dir_run[dir_idx(a, r->sign)][len_bucket(cm)]++;
        d->dir_peak[dir_idx(a, r->sign)][spd_bucket(cm_per_s(r->peak, d->dpi))]++;
        r->cand = cm >= 1.5 && r->peak > 0 && r->last_v >= 0.35 * r->peak;
        r->cand_sign = r->sign;
        r->cand_len = cm;
        r->cand_ms = r->last_ms;
    }
    r->sign = 0;
    r->len = r->peak = 0;
}

static void run_update(struct dev *d, int a, int p, double inst_counts_per_ms, double t_ms)
{
    struct runtrk *r = &d->rt[a];
    int sg = p < 0 ? -1 : 1;
    if (r->sign != 0 && t_ms - r->last_ms > RUN_GAP_MS) run_close(d, a);       /* silence ended the run */
    if (r->sign != 0 && sg != r->sign) {
        if (abs(p) <= 1) return;                                                 /* one count against the run: jitter */
        run_close(d, a);
        r->cand = false;                                                         /* a real reversal is not a lift */
    }
    if (r->sign == 0) {
        if (r->cand) {
            if (sg == r->cand_sign && t_ms - r->cand_ms > RUN_GAP_MS && t_ms - r->cand_ms <= LIFT_GAP_MS) {
                r->pend = true;                        /* a lift if this run turns out to be a real stroke */
                r->pend_len = r->cand_len;
                r->cand = false;
            } else if (t_ms - r->cand_ms > LIFT_GAP_MS) {
                r->cand = false;                       /* too long a pause to be a lift */
            }                                          /* else: keep it; the run that starts now decides when it ends */
        }
        r->sign = sg;
    }
    r->len += abs(p);
    if (inst_counts_per_ms > r->peak) r->peak = inst_counts_per_ms;
    r->last_v = inst_counts_per_ms;
    r->last_ms = t_ms;
}

static int spd_bucket(double cm_s)
{
    int b = 0;
    while (b < SPD_BUCKETS - 1 && cm_s >= spd_edges[b]) b++;
    return b;
}

/* A burst is continuous motion (gaps under 40 ms); its peak speed is what a flick looks like. */
static void burst_close(struct dev *d)
{
    if (d->burst_len >= 8) d->burst_hist[spd_bucket(d->burst_peak)]++;
    d->burst_len = 0;
    d->burst_peak = 0;
}

static void reset_speed_stats(struct dev *d)
{
    memset(d->spd_frames, 0, sizeof d->spd_frames);
    memset(d->spd_counts, 0, sizeof d->spd_counts);
    memset(d->burst_hist, 0, sizeof d->burst_hist);
    memset(d->ax_frames, 0, sizeof d->ax_frames);
    memset(d->ay_frames, 0, sizeof d->ay_frames);
    memset(d->dir_counts, 0, sizeof d->dir_counts);
    memset(d->run_hist, 0, sizeof d->run_hist);
    memset(d->lift_hist, 0, sizeof d->lift_hist);
    memset(d->lifts, 0, sizeof d->lifts);
    memset(d->dir_spd, 0, sizeof d->dir_spd);
    memset(d->dir_peak, 0, sizeof d->dir_peak);
    memset(d->dir_run, 0, sizeof d->dir_run);
    memset(d->dir_lift_len, 0, sizeof d->dir_lift_len);
    memset(d->dir_lifts, 0, sizeof d->dir_lifts);
    memset(d->vg_applied, 0, sizeof d->vg_applied);
    memset(d->vg_coupled, 0, sizeof d->vg_coupled);
    memset(d->rt, 0, sizeof d->rt);
    d->burst_len = 0;
    d->burst_peak = 0;
}

static int emit_motion(struct dev *d, const struct cfg *c, bool curve,
                       const struct input_event *syn, struct input_event *out, int n)
{
    double t_ms = (double)syn->input_event_sec * 1000.0 + (double)syn->input_event_usec / 1000.0;
    double dt = d->have_last ? t_ms - d->last_ms : 1000.0;
    if (dt < 0.05) dt = 0.05;
    d->last_ms = t_ms;
    d->have_last = true;

    /* Time-weighted moving average of speed (counts/ms). After an idle gap the first frame
     * counts as one poll interval wide so a flick is recognised without ramping up from zero. */
    double mag = hypot((double)d->px, (double)d->py);
    double dtr = dt > 4.0 ? 1.0 : dt;
    d->v = d->v * exp(-dt / c->window) + (mag / dtr) * (1.0 - exp(-dtr / c->window));
    d->vx = d->vx * exp(-dt / c->window) + (fabs((double)d->px) / dtr) * (1.0 - exp(-dtr / c->window));
    d->vy = d->vy * exp(-dt / c->window) + (fabs((double)d->py) / dtr) * (1.0 - exp(-dtr / c->window));

    double g = 1.0, gx = 1.0, gy = 1.0;
    if (curve && !d->no_dpi) {
        double cm = cm_per_s(d->v, d->dpi);
        int b = spd_bucket(cm);
        d->spd_frames[b]++;
        d->spd_counts[b] += (unsigned long long)(abs(d->px) + abs(d->py));
        if (d->burst_len > 0 && t_ms - d->burst_last_ms > 40.0) burst_close(d);
        d->burst_len++;
        d->burst_last_ms = t_ms;
        if (cm > d->burst_peak) d->burst_peak = cm;
        g = curve_gain(c, cm);
        double vx_cm = cm_per_s(d->vx, d->dpi), vy_cm = cm_per_s(d->vy, d->dpi);
        double ve = vertical_extra(c, vy_cm, d->py);
        gx = horizontal_gain(c, g, cm, vx_cm, d->px);
        gy = vertical_base_gain(c, g, cm, vx_cm, vy_cm, d->py) * ve;
        if (d->py) {
            int vi = d->py < 0 ? 0 : 1, band = vg_band(vy_cm);
            d->vg_applied[vi][band][vg_bucket(gy)]++;
            d->vg_coupled[vi][band][vg_bucket(g * ve)]++;
        }
        if (d->px) { d->dir_spd[dir_idx(0, d->px)][spd_bucket(cm_per_s(d->vx, d->dpi))]++; d->ax_frames[spd_bucket(cm_per_s(d->vx, d->dpi))]++; run_update(d, 0, d->px, fabs((double)d->px) / dtr, t_ms); }
        if (d->py) { d->dir_spd[dir_idx(1, d->py)][spd_bucket(cm_per_s(d->vy, d->dpi))]++; d->ay_frames[spd_bucket(cm_per_s(d->vy, d->dpi))]++; run_update(d, 1, d->py, fabs((double)d->py) / dtr, t_ms); }
        if (d->px) d->dir_counts[d->px < 0 ? 0 : 1] += (unsigned long long)abs(d->px);
        if (d->py) d->dir_counts[d->py < 0 ? 2 : 3] += (unsigned long long)abs(d->py);
        if (g > d->max_gain) d->max_gain = g;
        if (g < d->min_gain) d->min_gain = g;
    } else {
        d->rx = d->ry = 0;
    }
    double ox = d->px * gx + d->rx, oy = d->py * gy + d->ry;
    int ix = (int)floor(ox + 0.5), iy = (int)floor(oy + 0.5);
    d->rx = ox - ix;
    d->ry = oy - iy;

    d->frames++;
    activity_note((unsigned long long)(abs(d->px) + abs(d->py)));
    d->in_counts += (unsigned long long)(abs(d->px) + abs(d->py));
    d->out_counts += (unsigned long long)(abs(ix) + abs(iy));
    d->px = d->py = 0;

    if (ix) { out[n] = *syn; out[n].type = EV_REL; out[n].code = REL_X; out[n].value = ix; n++; }
    if (iy) { out[n] = *syn; out[n].type = EV_REL; out[n].code = REL_Y; out[n].value = iy; n++; }
    return n;
}

/* Returns the new output count. REL_X/REL_Y are held back until the frame's SYN_REPORT. */
static int handle_event(struct dev *d, const struct cfg *c, bool curve,
                        const struct input_event *ev, struct input_event *out, int n)
{
    if (ev->type == EV_REL && (ev->code == REL_X || ev->code == REL_Y)) {
        if (ev->code == REL_X) d->px += ev->value; else d->py += ev->value;
        return n;
    }
    if (ev->type == EV_SYN) {
        if (ev->code == SYN_DROPPED) { d->px = d->py = 0; return n; }
        if (ev->code == SYN_REPORT && (d->px || d->py)) n = emit_motion(d, c, curve, ev, out, n);
    }
    out[n++] = *ev;
    return n;
}

static void record_age(struct dev *d, double age_us)
{
    if (age_us < 0) age_us = 0;
    if (age_us > d->age_max_us) d->age_max_us = age_us;
    int b = 0;
    while (b < AGE_BUCKETS - 1 && age_us >= age_edges_us[b]) b++;
    d->age_hist[b]++;
}

/* ----------------------------------------------------------- uinput clone */

static int make_virtual(struct dev *d)
{
    int u = open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
    if (u < 0) { logf_("%s: cannot open /dev/uinput: %s", d->name, strerror(errno)); return -1; }

    unsigned long evb[NBITS(EV_MAX + 1)] = {0};
    if (ioctl(d->fd, EVIOCGBIT(0, sizeof evb), evb) < 0) goto fail;
    static const struct { int ev, code_max; unsigned long set; } maps[] = {
        {EV_KEY, KEY_MAX, UI_SET_KEYBIT},
        {EV_REL, REL_MAX, UI_SET_RELBIT},
        {EV_MSC, MSC_MAX, UI_SET_MSCBIT},
    };
    for (size_t i = 0; i < sizeof maps / sizeof *maps; i++) {
        if (!TEST_BIT(maps[i].ev, evb)) continue;
        if (ioctl(u, UI_SET_EVBIT, maps[i].ev) < 0) goto fail;
        unsigned long cb[NBITS(KEY_MAX + 1)] = {0};
        if (ioctl(d->fd, EVIOCGBIT(maps[i].ev, sizeof cb), cb) < 0) continue;
        for (int code = 0; code <= maps[i].code_max; code++)
            if (TEST_BIT(code, cb) && ioctl(u, maps[i].set, code) < 0) goto fail;
    }
    /* Composite receivers (e.g. wireless gaming dongles) also expose consumer-control axes such as ABS_VOLUME. */
    if (TEST_BIT(EV_ABS, evb)) {
        unsigned long ab[NBITS(ABS_MAX + 1)] = {0};
        if (ioctl(d->fd, EVIOCGBIT(EV_ABS, sizeof ab), ab) >= 0 && ioctl(u, UI_SET_EVBIT, EV_ABS) >= 0)
            for (int code = 0; code <= ABS_MAX; code++) {
                if (!TEST_BIT(code, ab)) continue;
                struct uinput_abs_setup as;
                memset(&as, 0, sizeof as);
                as.code = (__u16)code;
                if (ioctl(d->fd, EVIOCGABS(code), &as.absinfo) < 0 || ioctl(u, UI_SET_ABSBIT, code) < 0 ||
                    ioctl(u, UI_ABS_SETUP, &as) < 0) goto fail;
            }
    }
    unsigned long pb[NBITS(INPUT_PROP_MAX + 1)] = {0};
    if (ioctl(d->fd, EVIOCGPROP(sizeof pb), pb) >= 0)
        for (int p = 0; p <= INPUT_PROP_MAX; p++)
            if (TEST_BIT(p, pb)) ioctl(u, UI_SET_PROPBIT, p);

    struct uinput_setup us;
    memset(&us, 0, sizeof us);
    if (ioctl(d->fd, EVIOCGID, &us.id) < 0) goto fail;
    snprintf(us.name, UINPUT_MAX_NAME_SIZE, VIRT_PREFIX "%s", d->name);
    if (ioctl(u, UI_DEV_SETUP, &us) < 0 || ioctl(u, UI_DEV_CREATE) < 0) goto fail;
    return u;
fail:
    logf_("%s: cannot clone device: %s", d->name, strerror(errno));
    close(u);
    return -1;
}

static void detach(struct dev *d)
{
    if (!d->attached) return;
    if (d->ufd >= 0) { ioctl(d->ufd, UI_DEV_DESTROY); close(d->ufd); }
    if (d->fd >= 0) { ioctl(d->fd, EVIOCGRAB, 0); close(d->fd); }
    logf_("detached %s (%s)", d->name, d->path);
    d->attached = false;
    d->fd = d->ufd = -1;
}

static void write_all(struct dev *d, const struct input_event *out, int n)
{
    const char *p = (const char *)out;
    size_t total = (size_t)n * sizeof *out, off = 0;
    while (off < total) {
        ssize_t w = write(d->ufd, p + off, total - off);
        if (w < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN) {
                struct pollfd pf = {.fd = d->ufd, .events = POLLOUT};
                poll(&pf, 1, 5);
                continue;
            }
            logf_("%s: uinput write failed: %s", d->name, strerror(errno));
            return;
        }
        off += (size_t)w;
    }
}

static bool is_pointer_node(int fd)
{
    unsigned long evb[NBITS(EV_MAX + 1)] = {0}, rel[NBITS(REL_MAX + 1)] = {0},
                  key[NBITS(KEY_MAX + 1)] = {0}, abs_[NBITS(ABS_MAX + 1)] = {0};
    if (ioctl(fd, EVIOCGBIT(0, sizeof evb), evb) < 0) return false;
    if (!TEST_BIT(EV_REL, evb) || !TEST_BIT(EV_KEY, evb)) return false;
    if (ioctl(fd, EVIOCGBIT(EV_REL, sizeof rel), rel) < 0 || ioctl(fd, EVIOCGBIT(EV_KEY, sizeof key), key) < 0)
        return false;
    /* Absolute pointing devices (touchscreens, tablets) are never proxied; other ABS axes are fine. */
    if (TEST_BIT(EV_ABS, evb) && ioctl(fd, EVIOCGBIT(EV_ABS, sizeof abs_), abs_) >= 0 &&
        (TEST_BIT(ABS_X, abs_) || TEST_BIT(ABS_Y, abs_) || TEST_BIT(ABS_MT_POSITION_X, abs_)))
        return false;
    return TEST_BIT(REL_X, rel) && TEST_BIT(REL_Y, rel) && TEST_BIT(BTN_LEFT, key);
}

static bool want_name(const struct cfg *c, const char *name)
{
    if (!strncmp(name, VIRT_PREFIX, strlen(VIRT_PREFIX))) return false; /* never proxy our own clones */
    for (int i = 0; i < c->ndev; i++)
        if (!strcmp(c->devices[i], name)) return true;
    return false;
}

/* Returns the number of configured device names not currently proxied. */
static int scan_devices(struct state *st)
{
    DIR *dir = opendir("/dev/input");
    if (dir) {
        struct dirent *e;
        while ((e = readdir(dir))) {
            if (strncmp(e->d_name, "event", 5) || strlen(e->d_name) > 32) continue;
            char path[64];
            snprintf(path, sizeof path, "/dev/input/%.32s", e->d_name);
            bool have = false;
            for (int i = 0; i < MAX_DEV; i++)
                if (st->devs[i].attached && !strcmp(st->devs[i].path, path)) have = true;
            if (have) continue;
            int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
            if (fd < 0) continue;
            char name[NAME_LEN] = "";
            if (ioctl(fd, EVIOCGNAME(sizeof name), name) < 0 || !want_name(&st->cfg, name) || !is_pointer_node(fd)) {
                close(fd);
                continue;
            }
            struct dev *d = NULL;
            for (int i = 0; i < MAX_DEV; i++) if (!st->devs[i].attached) { d = &st->devs[i]; break; }
            if (!d) { close(fd); break; }
            memset(d, 0, sizeof *d);
            d->fd = fd;
            d->ufd = -1;
            snprintf(d->path, sizeof d->path, "%s", path);
            snprintf(d->name, sizeof d->name, "%s", name);
            d->dpi = dpi_for(&st->cfg, name);
            d->no_dpi = d->dpi <= 0;
            d->min_gain = 1e9;
            int clk = CLOCK_MONOTONIC;
            d->mono = ioctl(fd, EVIOCSCLOCKID, &clk) == 0;
            d->ufd = make_virtual(d);
            if (d->ufd < 0) { close(fd); continue; }
            if (ioctl(fd, EVIOCGRAB, 1) < 0) {
                logf_("%s: grab failed (%s): another program holds it", name, strerror(errno));
                ioctl(d->ufd, UI_DEV_DESTROY);
                close(d->ufd);
                close(fd);
                continue;
            }
            d->attached = true;
            if (d->no_dpi)
                logf_("proxying %s (%s): no DPI configured, passing through flat until `finals-accel measure` sets it",
                      name, path);
            else
                logf_("proxying %s (%s) at %g dpi", name, path, d->dpi);
        }
        closedir(dir);
    }
    int missing = 0;
    for (int i = 0; i < st->cfg.ndev; i++) {
        bool found = false;
        for (int j = 0; j < MAX_DEV; j++)
            if (st->devs[j].attached && !strcmp(st->devs[j].name, st->cfg.devices[i])) found = true;
        if (!found) missing++;
    }
    return missing;
}

/* ------------------------------------------------------------- Hyprland */

static int hypr_connect(const char *sock, bool nonblock)
{
    const char *rt = getenv("XDG_RUNTIME_DIR"), *sig = getenv("HYPRLAND_INSTANCE_SIGNATURE");
    if (!rt || !sig) return -1;
    struct sockaddr_un a = {.sun_family = AF_UNIX};
    if (snprintf(a.sun_path, sizeof a.sun_path, "%s/hypr/%s/%s", rt, sig, sock) >= (int)sizeof a.sun_path) return -1;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | (nonblock ? SOCK_NONBLOCK : 0), 0);
    if (fd < 0) return -1;
    if (connect(fd, (struct sockaddr *)&a, sizeof a) < 0) { close(fd); return -1; }
    return fd;
}

/* focus_class is one window class or a comma-separated list (THE FINALS and the aim trainer share one curve). */
static bool class_matches(const char *list, const char *cls)
{
    size_t n = strlen(cls);
    for (const char *p = list; *p;) {
        const char *e = strchr(p, ',');
        size_t len = e ? (size_t)(e - p) : strlen(p);
        if (n && len == n && !strncmp(p, cls, n)) return true;
        if (!e) break;
        p = e + 1;
    }
    return false;
}

static bool hypr_active_is(const char *focus_class)
{
    int fd = hypr_connect(".socket.sock", false);
    if (fd < 0) return false;
    static const char q[] = "activewindow";
    char buf[4096];
    size_t len = 0;
    if (write(fd, q, sizeof q - 1) == (ssize_t)(sizeof q - 1)) {
        struct pollfd pf = {.fd = fd, .events = POLLIN};
        while (len < sizeof buf - 1 && poll(&pf, 1, 300) > 0) {
            ssize_t r = read(fd, buf + len, sizeof buf - 1 - len);
            if (r <= 0) break;
            len += (size_t)r;
        }
    }
    close(fd);
    buf[len] = 0;
    char *p = strstr(buf, "class: ");
    if (!p) return false;
    p += 7;
    char *nl = strchr(p, '\n');
    if (nl) *nl = 0;
    return class_matches(focus_class, trim(p));
}

static void set_focus(struct state *st, bool focused)
{
    if (focused == st->focused) return;
    st->focused = focused;
    for (int i = 0; i < MAX_DEV; i++) st->devs[i].rx = st->devs[i].ry = 0;
    if (st->cfg.mode == MODE_AUTO) logf_("game window %s: curve %s", focused ? "focused" : "unfocused", focused ? "ON" : "off");
}

static void hypr_line(struct state *st, const char *line)
{
    static const char tag[] = "activewindow>>";
    if (strncmp(line, tag, sizeof tag - 1)) return;
    const char *p = line + sizeof tag - 1;
    char cls[NAME_LEN];
    size_t i = 0;
    while (*p && *p != ',' && i < sizeof cls - 1) cls[i++] = *p++;
    cls[i] = 0;
    set_focus(st, class_matches(st->cfg.focus_class, cls));
}

static void hypr_drain(struct state *st)
{
    ssize_t r = read(st->hypr_fd, st->hypr_buf + st->hypr_len, sizeof st->hypr_buf - 1 - st->hypr_len);
    if (r == 0 || (r < 0 && errno != EAGAIN && errno != EINTR)) {
        logf_("hyprland event socket closed; curve disabled until it returns");
        close(st->hypr_fd);
        st->hypr_fd = -1;
        st->hypr_len = 0;
        set_focus(st, false);
        return;
    }
    if (r < 0) return;
    st->hypr_len += (size_t)r;
    st->hypr_buf[st->hypr_len] = 0;
    char *start = st->hypr_buf, *nl;
    while ((nl = strchr(start, '\n'))) {
        *nl = 0;
        hypr_line(st, start);
        start = nl + 1;
    }
    st->hypr_len = strlen(start);
    memmove(st->hypr_buf, start, st->hypr_len + 1);
    if (st->hypr_len >= sizeof st->hypr_buf - 1) st->hypr_len = 0; /* runaway line: drop it */
}

static void hypr_ensure(struct state *st)
{
    if (st->hypr_fd >= 0 || st->cfg.mode != MODE_AUTO) return;
    st->hypr_fd = hypr_connect(".socket2.sock", true);
    if (st->hypr_fd < 0) return;
    st->hypr_len = 0;
    set_focus(st, hypr_active_is(st->cfg.focus_class));
    logf_("connected to hyprland events; focus class '%s', currently %s", st->cfg.focus_class,
          st->focused ? "focused" : "not focused");
}

/* ----------------------------------------------------------------- misc */

static bool curve_active(const struct state *st)
{
    return st->cfg.mode == MODE_ALWAYS || (st->cfg.mode == MODE_AUTO && st->focused);
}

static double mono_us(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1e6 + (double)ts.tv_nsec / 1e3;
}

static void write_u64_array(FILE *f, const char *key, const unsigned long long *a, int n)
{
    fprintf(f, ",\"%s\":[", key);
    for (int b = 0; b < n; b++) fprintf(f, "%s%llu", b ? "," : "", a[b]);
    fputc(']', f);
}

static void write_u64_matrix(FILE *f, const char *key, const unsigned long long *a, int rows, int cols)
{
    fprintf(f, ",\"%s\":[", key);
    for (int r = 0; r < rows; r++) {
        fputc(r ? ',' : '[', f);
        if (r) fputc('[', f);
        for (int c = 0; c < cols; c++) fprintf(f, "%s%llu", c ? "," : "", a[r * cols + c]);
        fputc(']', f);
    }
    fputc(']', f);
}

static void write_dev_json(FILE *f, struct dev *d)
{
    burst_close(d); /* count the burst in progress */
    fprintf(f, "{\"name\":\"%s\",\"path\":\"%s\",\"dpi\":%g,\"dpi_unset\":%s,\"frames\":%llu,"
               "\"in_counts\":%llu,\"out_counts\":%llu,\"max_gain\":%.3f,\"min_gain\":%.3f,"
               "\"age_max_us\":%.0f,\"age_clock_monotonic\":%s,\"age_hist_us_lt\":[50,100,250,500,1000,2000,\"inf\"]",
            d->name, d->path, d->dpi, d->no_dpi ? "true" : "false", d->frames, d->in_counts, d->out_counts,
            d->max_gain, d->min_gain > 1e8 ? 0.0 : d->min_gain, d->age_max_us, d->mono ? "true" : "false");
    write_u64_array(f, "age_hist", d->age_hist, AGE_BUCKETS);
    fputs(",\"speed_edges_cm_s\":[", f);
    for (int b = 0; b < SPD_BUCKETS - 1; b++) fprintf(f, "%s%g", b ? "," : "", spd_edges[b]);
    fputc(']', f);
    write_u64_array(f, "speed_frames", d->spd_frames, SPD_BUCKETS);
    write_u64_array(f, "speed_counts", d->spd_counts, SPD_BUCKETS);
    write_u64_array(f, "burst_peaks", d->burst_hist, SPD_BUCKETS);
    write_u64_array(f, "axis_x_frames", d->ax_frames, SPD_BUCKETS);
    write_u64_array(f, "axis_y_frames", d->ay_frames, SPD_BUCKETS);
    write_u64_array(f, "dir_counts", d->dir_counts, 4);
    fputs(",\"len_edges_cm\":[", f);
    for (int b = 0; b < LEN_BUCKETS - 1; b++) fprintf(f, "%s%g", b ? "," : "", len_edges_cm[b]);
    fputc(']', f);
    for (int a = 0; a < 2; a++) {                       /* include the run in progress, without disturbing the tracker */
        unsigned long long rh[LEN_BUCKETS];
        memcpy(rh, d->run_hist[a], sizeof rh);
        if (d->rt[a].sign != 0 && d->dpi > 0) {
            double cm = d->rt[a].len * 2.54 / d->dpi;
            if (cm >= 0.5) rh[len_bucket(cm)]++;
        }
        write_u64_array(f, a ? "run_len_y" : "run_len_x", rh, LEN_BUCKETS);
    }
    write_u64_array(f, "lift_len_x", d->lift_hist[0], LEN_BUCKETS);
    write_u64_array(f, "lift_len_y", d->lift_hist[1], LEN_BUCKETS);
    write_u64_array(f, "lifts", d->lifts, 2);
    /* index order of every per-direction array: left, right, up, down */
    write_u64_matrix(f, "dir_speed_frames", &d->dir_spd[0][0], 4, SPD_BUCKETS);
    write_u64_matrix(f, "dir_peak_speeds", &d->dir_peak[0][0], 4, SPD_BUCKETS);
    write_u64_matrix(f, "dir_run_len", &d->dir_run[0][0], 4, LEN_BUCKETS);
    write_u64_matrix(f, "dir_lift_len", &d->dir_lift_len[0][0], 4, LEN_BUCKETS);
    write_u64_array(f, "dir_lifts", d->dir_lifts, 4);
    fputs(",\"vgain_band_edges_cm_s\":[", f);
    for (int b = 0; b < VG_BANDS - 1; b++) fprintf(f, "%s%g", b ? "," : "", vg_band_edges[b]);
    fputs("],\"vgain_edges\":[", f);
    for (int b = 0; b < VG_BUCKETS - 1; b++) fprintf(f, "%s%g", b ? "," : "", vg_gain_edges[b]);
    fputc(']', f);
    /* rows: up bands 0..5 then down bands 0..5 */
    write_u64_matrix(f, "vgain_applied", &d->vg_applied[0][0][0], 2 * VG_BANDS, VG_BUCKETS);
    write_u64_matrix(f, "vgain_coupled", &d->vg_coupled[0][0][0], 2 * VG_BANDS, VG_BUCKETS);
    fputc('}', f);
}

static void write_stats_file(struct state *st, const char *path);

static void dump_stats(struct state *st, bool archive)
{
    char path[512];
    if (st->cfg.stats_path[0]) snprintf(path, sizeof path, "%s", st->cfg.stats_path);
    else {
        const char *sh = getenv("XDG_STATE_HOME"), *home = getenv("HOME");
        if (sh) snprintf(path, sizeof path, "%s/finals-mouse-accel/stats.json", sh);
        else snprintf(path, sizeof path, "%s/.local/state/finals-mouse-accel/stats.json", home ? home : ".");
    }
    write_stats_file(st, path);
    if (archive) {
        char arch[560];
        const char *slash = strrchr(path, '/');
        snprintf(arch, sizeof arch, "%.*s/session-%lld.json", slash ? (int)(slash - path) : 1, slash ? path : ".",
                 (long long)time(NULL));
        write_stats_file(st, arch);
    }
}

static void write_stats_file(struct state *st, const char *path)
{
    char tmp[580], dir[512];
    snprintf(dir, sizeof dir, "%s", path);
    char *slash = strrchr(dir, '/');
    if (slash) { *slash = 0; mkdir(dir, 0700); }
    snprintf(tmp, sizeof tmp, "%s.tmp", path);
    FILE *f = fopen(tmp, "w");
    if (!f) { logf_("stats: cannot write %s: %s", tmp, strerror(errno)); return; }
    fprintf(f, "{\"unix_time\":%lld,\"curve_active\":%s,\"mode\":\"%s\",\"focused\":%s,\"devices\":[",
            (long long)time(NULL), curve_active(st) ? "true" : "false",
            st->cfg.mode == MODE_AUTO ? "auto" : st->cfg.mode == MODE_ALWAYS ? "always" : "off",
            st->focused ? "true" : "false");
    bool first = true;
    for (int i = 0; i < MAX_DEV; i++) {
        struct dev *d = &st->devs[i];
        if (!d->attached) continue;
        if (!first) fputc(',', f);
        write_dev_json(f, d);
        first = false;
    }
    fputs("]}\n", f);
    fclose(f);
    rename(tmp, path);
}

static void usage(void)
{
    fputs("usage: accel-proxy --config FILE            run as a proxy (service mode)\n"
          "       accel-proxy --config FILE --check   validate the config and exit\n"
          "       accel-proxy --config FILE --print-curve [--dpi N]\n"
          "       accel-proxy --config FILE --gain-at 5,12.5,40   print the gain at arbitrary hand speeds (cm/s)\n"
          "       accel-proxy --config FILE --vertical-at 5,12.5,40  print speed, gain moving down, gain moving up\n"
          "       accel-proxy --config FILE --directions-at 5,12.5,40  print speed, gain left, right, up, down (pure single-direction movement)\n"
          "       accel-proxy --config FILE --pipe (--curve|--flat) [--dpi N] [--stats-out FILE]\n"
          "                    filter raw struct input_event records stdin -> stdout (tests)\n", stderr);
}

static int run_pipe(const struct cfg *c, bool curve, double dpi, const char *stats_out)
{
    struct dev d;
    memset(&d, 0, sizeof d);
    d.dpi = dpi;
    d.min_gain = 1e9;
    struct input_event in[BATCH], out[BATCH * 3];
    for (;;) {
        size_t got = fread(in, sizeof *in, BATCH, stdin);
        if (!got) break;
        int n = 0;
        for (size_t i = 0; i < got; i++) n = handle_event(&d, c, curve, &in[i], out, n);
        if (n && fwrite(out, sizeof *out, (size_t)n, stdout) != (size_t)n) return 1;
    }
    fflush(stdout);
    if (stats_out) {
        FILE *f = fopen(stats_out, "w");
        if (!f) return 1;
        fputs("{\"devices\":[", f);
        write_dev_json(f, &d);
        fputs("]}\n", f);
        fclose(f);
    }
    return 0;
}

static int run_service(struct state *st)
{
    sigset_t mask;
    sigemptyset(&mask);
    int sigs[] = {SIGTERM, SIGINT, SIGHUP, SIGUSR1, SIGUSR2};
    for (size_t i = 0; i < sizeof sigs / sizeof *sigs; i++) sigaddset(&mask, sigs[i]);
    sigprocmask(SIG_BLOCK, &mask, NULL);
    int sfd = signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK);
    if (sfd < 0) { logf_("signalfd: %s", strerror(errno)); return 1; }

    for (int i = 0; i < MAX_DEV; i++) st->devs[i].fd = st->devs[i].ufd = -1;
    st->hypr_fd = -1;
    activity_open();
    int missing = scan_devices(st);
    hypr_ensure(st);
    double next_retry_us = mono_us() + 2e6;
    bool running = true;

    while (running) {
        struct pollfd pf[MAX_DEV + 2];
        int dev_of[MAX_DEV + 2], np = 0;
        pf[np] = (struct pollfd){.fd = sfd, .events = POLLIN};
        dev_of[np++] = -1;
        if (st->hypr_fd >= 0) { pf[np] = (struct pollfd){.fd = st->hypr_fd, .events = POLLIN}; dev_of[np++] = -2; }
        for (int i = 0; i < MAX_DEV; i++)
            if (st->devs[i].attached) { pf[np] = (struct pollfd){.fd = st->devs[i].fd, .events = POLLIN}; dev_of[np++] = i; }

        /* Reattach unplugged/late mice and reconnect to Hyprland at most every 2 s, never per event. */
        bool retry = missing > 0 || (st->cfg.mode == MODE_AUTO && st->hypr_fd < 0);
        double wait_ms = -1;
        if (retry) {
            wait_ms = (next_retry_us - mono_us()) / 1e3;
            if (wait_ms < 0) wait_ms = 0;
        }
        int pr = poll(pf, (nfds_t)np, retry ? (int)wait_ms + 1 : -1);
        if (pr < 0 && errno != EINTR) { logf_("poll: %s", strerror(errno)); break; }
        if (retry && mono_us() >= next_retry_us) {
            missing = scan_devices(st);
            hypr_ensure(st);
            next_retry_us = mono_us() + 2e6;
        }
        for (int k = 0; k < np && pr > 0; k++) {
            if (!(pf[k].revents & (POLLIN | POLLERR | POLLHUP))) continue;
            if (dev_of[k] == -1) {
                struct signalfd_siginfo si;
                while (read(sfd, &si, sizeof si) == (ssize_t)sizeof si) {
                    if (si.ssi_signo == SIGUSR2) dump_stats(st, false);
                    else if (si.ssi_signo == SIGHUP) {
                        for (int i = 0; i < MAX_DEV; i++) reset_speed_stats(&st->devs[i]);
                        logf_("speed statistics reset");
                    } else if (si.ssi_signo == SIGUSR1) {
                        struct cfg nc;
                        if (cfg_load(st->cfg_path, &nc) == 0) {
                            st->cfg = nc;
                            for (int i = 0; i < MAX_DEV; i++)
                                if (st->devs[i].attached) {
                                    st->devs[i].dpi = dpi_for(&st->cfg, st->devs[i].name);
                                    st->devs[i].no_dpi = st->devs[i].dpi <= 0;
                                }
                            if (st->cfg.mode != MODE_AUTO && st->hypr_fd >= 0) { close(st->hypr_fd); st->hypr_fd = -1; set_focus(st, false); }
                            missing = scan_devices(st);
                            hypr_ensure(st);
                            logf_("config reloaded");
                        } else logf_("config reload rejected; keeping previous settings");
                    } else running = false;
                }
            } else if (dev_of[k] == -2) {
                hypr_drain(st);
            } else {
                struct dev *d = &st->devs[dev_of[k]];
                struct input_event in[BATCH], out[BATCH * 3];
                bool curve = curve_active(st);
                for (;;) {
                    ssize_t r = read(d->fd, in, sizeof in);
                    if (r < 0) {
                        if (errno == EAGAIN || errno == EINTR) break;
                        detach(d);
                        missing = 1;
                        break;
                    }
                    int cnt = (int)(r / (ssize_t)sizeof *in), n = 0;
                    for (int i = 0; i < cnt; i++) n = handle_event(d, &st->cfg, curve, &in[i], out, n);
                    if (n) write_all(d, out, n);
                    if (d->mono) {
                        double now = mono_us();
                        for (int i = 0; i < cnt; i++)
                            if (in[i].type == EV_SYN && in[i].code == SYN_REPORT)
                                record_age(d, now - ((double)in[i].input_event_sec * 1e6 +
                                                     (double)in[i].input_event_usec));
                    }
                    if (cnt < BATCH) break;
                }
            }
        }
    }
    dump_stats(st, true); /* leave the session's numbers behind for `finals-accel speeds` */
    if (g_activity_path[0]) unlink(g_activity_path);
    for (int i = 0; i < MAX_DEV; i++) detach(&st->devs[i]);
    if (st->hypr_fd >= 0) close(st->hypr_fd);
    logf_("stopped; physical mice are back on the normal input path");
    return 0;
}

#ifndef ACCEL_PROXY_NO_MAIN
int main(int argc, char **argv)
{
    const char *cfg_path = NULL;
    bool check = false, print_curve = false, pipe_mode = false, force_curve = false, force_flat = false;
    double dpi_override = 0;
    const char *stats_out = NULL, *gain_at = NULL, *vertical_at = NULL, *directions_at = NULL;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--config") && i + 1 < argc) cfg_path = argv[++i];
        else if (!strcmp(argv[i], "--check")) check = true;
        else if (!strcmp(argv[i], "--print-curve")) print_curve = true;
        else if (!strcmp(argv[i], "--pipe")) pipe_mode = true;
        else if (!strcmp(argv[i], "--curve")) force_curve = true;
        else if (!strcmp(argv[i], "--flat")) force_flat = true;
        else if (!strcmp(argv[i], "--dpi") && i + 1 < argc) dpi_override = atof(argv[++i]);
        else if (!strcmp(argv[i], "--stats-out") && i + 1 < argc) stats_out = argv[++i];
        else if (!strcmp(argv[i], "--gain-at") && i + 1 < argc) gain_at = argv[++i];
        else if (!strcmp(argv[i], "--vertical-at") && i + 1 < argc) vertical_at = argv[++i];
        else if (!strcmp(argv[i], "--directions-at") && i + 1 < argc) directions_at = argv[++i];
        else { usage(); return 2; }
    }
    if (!cfg_path) { usage(); return 2; }

    static struct state st;
    snprintf(st.cfg_path, sizeof st.cfg_path, "%s", cfg_path);
    if (cfg_load(cfg_path, &st.cfg) != 0) return 2;
    if (check) { puts("config ok"); return 0; }

    double dpi = dpi_override > 0 ? dpi_override : st.cfg.dpi;
    if (directions_at) {
        static char dlist[1 << 16];
        if (strlen(directions_at) >= sizeof dlist) { logf_("--directions-at list is too long"); return 2; }
        snprintf(dlist, sizeof dlist, "%s", directions_at);
        for (char *tok = strtok(dlist, ","); tok; tok = strtok(NULL, ",")) {
            double v = atof(tok), g = curve_gain(&st.cfg, v);
            if (v >= 0)
                printf("%.6f %.6f %.6f %.6f %.6f\n", v, horizontal_gain(&st.cfg, g, v, v, -1), horizontal_gain(&st.cfg, g, v, v, 1),
                       g * vertical_extra(&st.cfg, v, -1), g * vertical_extra(&st.cfg, v, 1));
        }
        return 0;
    }
    if (vertical_at) {
        static char vlist[1 << 16];
        if (strlen(vertical_at) >= sizeof vlist) { logf_("--vertical-at list is too long"); return 2; }
        snprintf(vlist, sizeof vlist, "%s", vertical_at);
        for (char *tok = strtok(vlist, ","); tok; tok = strtok(NULL, ",")) {
            double v = atof(tok), g = curve_gain(&st.cfg, v);
            if (v >= 0) printf("%.6f %.6f %.6f\n", v, g * vertical_extra(&st.cfg, v, 1), g * vertical_extra(&st.cfg, v, -1));
        }
        return 0;
    }
    if (gain_at) {
        static char list[1 << 16];
        if (strlen(gain_at) >= sizeof list) { logf_("--gain-at list is too long (max %zu bytes)", sizeof list - 1); return 2; }
        snprintf(list, sizeof list, "%s", gain_at);
        for (char *tok = strtok(list, ","); tok; tok = strtok(NULL, ",")) {
            double v = atof(tok);
            if (v >= 0) printf("%.6f %.6f\n", v, curve_gain(&st.cfg, v));
        }
        return 0;
    }
    if (print_curve) {
        /* The curve is in cm/s, so it does not depend on DPI; only the counts/ms column does. */
        if (st.cfg.curve == CURVE_TABLE)
            printf("# curve table  %d points  base %g  window %g ms  dpi %g\n", st.cfg.npoints, st.cfg.base,
                   st.cfg.window, dpi);
        else if (st.cfg.curve == CURVE_SYNC)
            printf("# curve sync  sync %g cm/s  motivity %g  gamma %g  smooth %g  base %g  window %g ms  dpi %g\n",
                   st.cfg.sync, st.cfg.motivity, st.cfg.gamma, st.cfg.smooth, st.cfg.base, st.cfg.window, dpi);
        else
            printf("# curve classic  base %g  offset %g cm/s  ramp %g cm/s  cap x%g  window %g ms  dpi %g\n",
                   st.cfg.base, st.cfg.offset, st.cfg.ramp, st.cfg.cap, st.cfg.window, dpi);
        printf("# hand_cm_s  gain  screen_equiv_cm_s  counts_per_ms\n");
        static const double speeds[] = {0, 2, 4, 6, 8, 10, 12, 15, 20, 25, 30, 35, 40, 50, 60, 70, 80, 100, 120, 150, 200};
        for (size_t i = 0; i < sizeof speeds / sizeof *speeds; i++) {
            double v = speeds[i], g = curve_gain(&st.cfg, v);
            printf("%.0f %.4f %.1f %.2f\n", v, g, v * g, dpi > 0 ? v * dpi / 2.54 / 1000.0 : 0.0);
        }
        return 0;
    }
    if (pipe_mode) {
        if (force_curve == force_flat || dpi <= 0) {
            if (dpi <= 0) logf_("--pipe needs a DPI (set `dpi` in the config or pass --dpi N)");
            usage();
            return 2;
        }
        return run_pipe(&st.cfg, force_curve, dpi, stats_out);
    }
    return run_service(&st);
}
#endif
