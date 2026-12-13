/*
 * Synthetic input-event replay unit tests for accel-proxy.c (no root, no /dev/uinput).
 *
 * Replays recorded struct input_event streams (REL_X, REL_Y, EV_KEY buttons, REL_WHEEL,
 * REL_HWHEEL, and SYN_REPORT) directly through handle_event() and asserts:
 *   1. Exact bit-for-bit scaled REL_X / REL_Y output matching the documented accel curve
 *      and sub-count remainder accumulator (both below-offset 1:1 and high-speed capped).
 *   2. Exact unchanged passthrough of all button (EV_KEY) and scroll wheel (REL_WHEEL /
 *      REL_HWHEEL) events, including type, code, value, and timestamp.
 *   3. Exact 1:1 passthrough of motion, buttons, and wheel in flat mode (curve = false).
 */
#define ACCEL_PROXY_NO_MAIN
#include "../accel-proxy.c"

#include <assert.h>

static int g_failures = 0;

#define CHECK(cond, fmt, ...)                                                        \
    do {                                                                             \
        if (!(cond)) {                                                               \
            fprintf(stderr, "FAIL [%s:%d]: " fmt "\n", __func__, __LINE__,           \
                    ##__VA_ARGS__);                                                  \
            g_failures++;                                                            \
            return;                                                                  \
        }                                                                            \
    } while (0)

static struct input_event make_ev(long long t_us, __u16 type, __u16 code, __s32 value)
{
    struct input_event ev;
    memset(&ev, 0, sizeof ev);
    ev.input_event_sec = (time_t)(t_us / 1000000LL);
    ev.input_event_usec = (suseconds_t)(t_us % 1000000LL);
    ev.type = type;
    ev.code = code;
    ev.value = value;
    return ev;
}

struct synth_frame {
    long long t_us;
    int dx;
    int dy;
    int has_extra;
    __u16 extra_type;
    __u16 extra_code;
    __s32 extra_value;
};

struct ref_state {
    double v, vx, vy, last_ms, rx, ry;
    bool have_last;
};

static void ref_step(struct ref_state *rs, const struct cfg *c, double dpi, bool curve,
                     long long t_us, int dx, int dy, int *want_x, int *want_y)
{
    double t_ms = (double)(t_us / 1000000LL) * 1000.0 + (double)(t_us % 1000000LL) / 1000.0;
    double dt = rs->have_last ? t_ms - rs->last_ms : 1000.0;
    if (dt < 0.05) dt = 0.05;
    rs->last_ms = t_ms;
    rs->have_last = true;

    double mag = hypot((double)dx, (double)dy);
    double dtr = dt > 4.0 ? 1.0 : dt;
    rs->v = rs->v * exp(-dt / c->window) + (mag / dtr) * (1.0 - exp(-dtr / c->window));
    rs->vx = rs->vx * exp(-dt / c->window) + (fabs((double)dx) / dtr) * (1.0 - exp(-dtr / c->window));
    rs->vy = rs->vy * exp(-dt / c->window) + (fabs((double)dy) / dtr) * (1.0 - exp(-dtr / c->window));

    double g = 1.0;
    if (curve) {
        double cm_s = rs->v * 1000.0 * 2.54 / dpi;
        double x = (cm_s - c->offset) / c->ramp;
        g = x <= 0.0 ? c->base : c->base * (1.0 + (c->cap - 1.0) * (1.0 - exp(-x * x)));
    } else {
        rs->rx = rs->ry = 0.0;
    }
    double ox = dx * g + rs->rx;
    double oy = dy * g + rs->ry;
    *want_x = (int)floor(ox + 0.5);
    *want_y = (int)floor(oy + 0.5);
    rs->rx = ox - *want_x;
    rs->ry = oy - *want_y;
}

static void init_classic_cfg(struct cfg *c)
{
    cfg_defaults(c);
    c->dpi = 800.0;
    c->curve = CURVE_CLASSIC;
    c->base = 1.0;
    c->offset = 30.0;
    c->ramp = 40.0;
    c->cap = 1.5;
    c->window = 5.0;
    c->mode = MODE_ALWAYS;
}

static void test_replay_mixed_motion_buttons_and_wheel(void)
{
    struct cfg c;
    init_classic_cfg(&c);

    struct dev d;
    memset(&d, 0, sizeof d);
    d.dpi = c.dpi;
    d.min_gain = 1e9;

    struct ref_state rs;
    memset(&rs, 0, sizeof rs);

    /*
     * Recorded synthetic stream:
     *   Frames  0..29: slow motion (dx=5, dy=0 @ 1 kHz -> ~15.9 cm/s < 30 cm/s offset) -> gain 1.0
     *   Frames 30..89: fast flick (dx=50, dy=-25 @ 1 kHz -> ~177.5 cm/s) -> saturates near cap 1.5x
     *   Interleaved with BTN_LEFT, BTN_RIGHT, BTN_SIDE, REL_WHEEL, and REL_HWHEEL events,
     *   including pure button/wheel frames with zero motion.
     */
    struct synth_frame seq[94];
    int nseq = 0;
    long long t_us = 1000000LL; /* 1.0 s */

    for (int i = 0; i < 30; i++, t_us += 1000LL) {
        struct synth_frame f = {t_us, 5, 0, 0, 0, 0, 0};
        if (i == 5)  { f.has_extra = 1; f.extra_type = EV_KEY; f.extra_code = BTN_LEFT;   f.extra_value = 1; }
        if (i == 12) { f.has_extra = 1; f.extra_type = EV_REL; f.extra_code = REL_WHEEL;  f.extra_value = 1; }
        if (i == 18) { f.has_extra = 1; f.extra_type = EV_KEY; f.extra_code = BTN_LEFT;   f.extra_value = 0; }
        if (i == 24) { f.has_extra = 1; f.extra_type = EV_REL; f.extra_code = REL_HWHEEL; f.extra_value = -1; }
        seq[nseq++] = f;
    }

    /* Two pure non-motion frames (button & wheel only): must pass through without disturbing speed. */
    seq[nseq++] = (struct synth_frame){t_us, 0, 0, 1, EV_KEY, BTN_RIGHT, 1}; t_us += 1000LL;
    seq[nseq++] = (struct synth_frame){t_us, 0, 0, 1, EV_REL, REL_WHEEL, -2}; t_us += 1000LL;

    for (int i = 0; i < 60; i++, t_us += 1000LL) {
        struct synth_frame f = {t_us, 50, -25, 0, 0, 0, 0};
        if (i == 10) { f.has_extra = 1; f.extra_type = EV_KEY; f.extra_code = BTN_LEFT;   f.extra_value = 1; }
        if (i == 25) { f.has_extra = 1; f.extra_type = EV_REL; f.extra_code = REL_WHEEL;  f.extra_value = -1; }
        if (i == 40) { f.has_extra = 1; f.extra_type = EV_KEY; f.extra_code = BTN_RIGHT;  f.extra_value = 0; }
        if (i == 50) { f.has_extra = 1; f.extra_type = EV_KEY; f.extra_code = BTN_SIDE;   f.extra_value = 1; }
        if (i == 55) { f.has_extra = 1; f.extra_type = EV_REL; f.extra_code = REL_HWHEEL; f.extra_value = 1; }
        seq[nseq++] = f;
    }

    /* Closing button release frame */
    seq[nseq++] = (struct synth_frame){t_us, 0, 0, 1, EV_KEY, BTN_LEFT, 0}; t_us += 1000LL;
    seq[nseq++] = (struct synth_frame){t_us, 0, 0, 1, EV_KEY, BTN_SIDE, 0};

    long long fast_in_x = 0, fast_out_x = 0, fast_in_y = 0, fast_out_y = 0;
    int extras_verified = 0;

    for (int i = 0; i < nseq; i++) {
        const struct synth_frame *sf = &seq[i];
        struct input_event out[16];
        int n = 0;

        if (sf->has_extra) {
            struct input_event ev = make_ev(sf->t_us, sf->extra_type, sf->extra_code, sf->extra_value);
            n = handle_event(&d, &c, true, &ev, out, n);
        }
        if (sf->dx != 0) {
            struct input_event ev = make_ev(sf->t_us, EV_REL, REL_X, sf->dx);
            n = handle_event(&d, &c, true, &ev, out, n);
        }
        if (sf->dy != 0) {
            struct input_event ev = make_ev(sf->t_us, EV_REL, REL_Y, sf->dy);
            n = handle_event(&d, &c, true, &ev, out, n);
        }
        struct input_event syn = make_ev(sf->t_us, EV_SYN, SYN_REPORT, 0);
        n = handle_event(&d, &c, true, &syn, out, n);

        /* Extract output motion, extras, and verify SYN_REPORT terminates the frame. */
        CHECK(n >= 1 && out[n - 1].type == EV_SYN && out[n - 1].code == SYN_REPORT,
              "frame %d missing terminating SYN_REPORT", i);

        int got_x = 0, got_y = 0;
        int extra_count = 0;
        struct input_event got_extra;
        memset(&got_extra, 0, sizeof got_extra);

        for (int k = 0; k < n - 1; k++) {
            if (out[k].type == EV_REL && out[k].code == REL_X) got_x += out[k].value;
            else if (out[k].type == EV_REL && out[k].code == REL_Y) got_y += out[k].value;
            else {
                got_extra = out[k];
                extra_count++;
            }
        }

        /* Assert exact passthrough of button and wheel events. */
        CHECK(extra_count == sf->has_extra, "frame %d extra event count %d != %d", i, extra_count, sf->has_extra);
        if (sf->has_extra) {
            CHECK(got_extra.type == sf->extra_type &&
                  got_extra.code == sf->extra_code &&
                  got_extra.value == sf->extra_value &&
                  got_extra.input_event_sec == (time_t)(sf->t_us / 1000000LL) &&
                  got_extra.input_event_usec == (suseconds_t)(sf->t_us % 1000000LL),
                  "frame %d button/wheel event mutated: got (%u,%u,%d) want (%u,%u,%d)",
                  i, got_extra.type, got_extra.code, got_extra.value,
                  sf->extra_type, sf->extra_code, sf->extra_value);
            extras_verified++;
        }

        /* Assert exact scaled motion output. */
        int want_x = 0, want_y = 0;
        if (sf->dx != 0 || sf->dy != 0) {
            ref_step(&rs, &c, c.dpi, true, sf->t_us, sf->dx, sf->dy, &want_x, &want_y);
        }
        CHECK(got_x == want_x && got_y == want_y,
              "frame %d motion mismatch: got (%d, %d) want (%d, %d)", i, got_x, got_y, want_x, want_y);

        if (i < 30) {
            CHECK(got_x == 5 && got_y == 0, "slow frame %d should be 1:1, got (%d,%d)", i, got_x, got_y);
        } else if (i >= 52 && i < 92) {
            fast_in_x += sf->dx;
            fast_out_x += got_x;
            fast_in_y += sf->dy;
            fast_out_y += got_y;
        }
    }

    CHECK(extras_verified == 13, "expected 13 button/wheel passthrough events, checked %d", extras_verified);

    double ratio_x = (double)fast_out_x / (double)fast_in_x;
    double ratio_y = (double)fast_out_y / (double)fast_in_y;
    CHECK(fabs(ratio_x - 1.5) < 0.01, "fast flick X steady gain %.4f not near cap 1.5", ratio_x);
    CHECK(fabs(ratio_y - 1.5) < 0.01, "fast flick Y steady gain %.4f not near cap 1.5", ratio_y);
    printf("PASS test_replay_mixed_motion_buttons_and_wheel (94 frames, 13 button/wheel events, fast gain %.4fx)\n",
           ratio_x);
}

static void test_replay_flat_mode_exact_passthrough(void)
{
    struct cfg c;
    init_classic_cfg(&c);

    struct dev d;
    memset(&d, 0, sizeof d);
    d.dpi = c.dpi;
    d.min_gain = 1e9;

    for (int i = 0; i < 40; i++) {
        long long t_us = 2000000LL + i * 1000LL;
        int dx = (i % 2 == 0) ? 60 : -45;
        int dy = (i % 3 == 0) ? 30 : -15;
        struct input_event out[16];
        int n = 0;

        if (i == 7) {
            struct input_event w = make_ev(t_us, EV_REL, REL_WHEEL, 3);
            n = handle_event(&d, &c, false, &w, out, n);
        }
        if (i == 19) {
            struct input_event b = make_ev(t_us, EV_KEY, BTN_MIDDLE, 1);
            n = handle_event(&d, &c, false, &b, out, n);
        }
        struct input_event ex = make_ev(t_us, EV_REL, REL_X, dx);
        struct input_event ey = make_ev(t_us, EV_REL, REL_Y, dy);
        struct input_event syn = make_ev(t_us, EV_SYN, SYN_REPORT, 0);
        n = handle_event(&d, &c, false, &ex, out, n);
        n = handle_event(&d, &c, false, &ey, out, n);
        n = handle_event(&d, &c, false, &syn, out, n);

        int got_x = 0, got_y = 0, got_wheel = 0, got_btn = 0;
        for (int k = 0; k < n; k++) {
            if (out[k].type == EV_REL && out[k].code == REL_X) got_x += out[k].value;
            else if (out[k].type == EV_REL && out[k].code == REL_Y) got_y += out[k].value;
            else if (out[k].type == EV_REL && out[k].code == REL_WHEEL) got_wheel = out[k].value;
            else if (out[k].type == EV_KEY && out[k].code == BTN_MIDDLE) got_btn = out[k].value;
        }
        CHECK(got_x == dx && got_y == dy, "flat frame %d got (%d,%d) want (%d,%d)", i, got_x, got_y, dx, dy);
        if (i == 7) CHECK(got_wheel == 3, "flat wheel got %d want 3", got_wheel);
        if (i == 19) CHECK(got_btn == 1, "flat button got %d want 1", got_btn);
    }
    printf("PASS test_replay_flat_mode_exact_passthrough (40 frames)\n");
}

int main(void)
{
    test_replay_mixed_motion_buttons_and_wheel();
    test_replay_flat_mode_exact_passthrough();
    if (g_failures) {
        fprintf(stderr, "C replay unit tests FAILED (%d failure(s))\n", g_failures);
        return 1;
    }
    printf("ALL C synthetic input-event replay tests passed.\n");
    return 0;
}
