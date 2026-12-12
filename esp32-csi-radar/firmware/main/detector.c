#include "detector.h"

#include <math.h>
#include <string.h>

#define EMA_ALPHA        0.3f
#define CONFIRM_FRAMES   3       /* consecutive frames above threshold */
#define MIN_MARGIN       1.3f    /* threshold is at least 1.3x the baseline */

/* LLTF subcarrier order in the ESP32 buffer is 0..31, -32..-1.
 * Usable: +1..+26 (idx 1..26) and -26..-1 (idx 38..63). */
static inline bool sc_usable(int idx)
{
    return (idx >= 1 && idx <= 26) || (idx >= 38 && idx <= 63);
}

void det_init(detector_t *d, float k_sigma, uint32_t calib_ms, uint32_t hold_ms)
{
    memset(d, 0, sizeof(*d));
    d->k_sigma  = k_sigma;
    d->calib_ms = calib_ms;
    d->hold_ms  = hold_ms;
    d->state    = DET_CALIBRATING;
}

void det_start_calibration(detector_t *d, uint32_t now_ms)
{
    d->state          = DET_CALIBRATING;
    d->calib_start_ms = now_ms;
    d->calib_n        = 0;
    d->calib_mean     = 0;
    d->calib_m2       = 0;
    d->above_count    = 0;
}

int det_calib_progress(const detector_t *d, uint32_t now_ms)
{
    if (d->state != DET_CALIBRATING || d->calib_ms == 0) {
        return 100;
    }
    uint32_t el = now_ms - d->calib_start_ms;
    int p = (int)((100ULL * el) / d->calib_ms);
    return p > 100 ? 100 : p;
}

int det_amplitudes(const int8_t *buf, int len, float out[DET_NUM_SC])
{
    if (len < 128) {
        return 0;
    }
    int n = 0;
    for (int idx = 0; idx < 64; idx++) {
        if (!sc_usable(idx)) {
            continue;
        }
        float im = buf[2 * idx];
        float re = buf[2 * idx + 1];
        out[n++] = sqrtf(im * im + re * re);
    }
    return n;
}

static float median52(const float *v)
{
    float t[DET_NUM_SC];
    memcpy(t, v, sizeof(t));
    /* insertion sort: 52 elements, 50 times a second - cheap enough */
    for (int i = 1; i < DET_NUM_SC; i++) {
        float x = t[i];
        int j = i - 1;
        while (j >= 0 && t[j] > x) {
            t[j + 1] = t[j];
            j--;
        }
        t[j + 1] = x;
    }
    return 0.5f * (t[DET_NUM_SC / 2 - 1] + t[DET_NUM_SC / 2]);
}

static float window_motion(const detector_t *d)
{
    const int n = d->win_count;
    float acc = 0;
    for (int k = 0; k < DET_NUM_SC; k++) {
        float s = 0, s2 = 0;
        for (int i = 0; i < n; i++) {
            float x = d->win[i][k];
            s  += x;
            s2 += x * x;
        }
        float mean = s / n;
        float var  = s2 / n - mean * mean;
        acc += var > 0 ? sqrtf(var) : 0;
    }
    return acc / DET_NUM_SC;
}

bool det_update(detector_t *d, const int8_t *buf, int len, uint32_t now_ms)
{
    float amp[DET_NUM_SC];
    if (det_amplitudes(buf, len, amp) != DET_NUM_SC) {
        return false;
    }
    float med = median52(amp);
    if (med < 0.5f) {
        return false;               /* empty / corrupt frame */
    }

    float *slot = d->win[d->win_pos];
    for (int k = 0; k < DET_NUM_SC; k++) {
        slot[k] = amp[k] / med;
    }
    d->win_pos = (d->win_pos + 1) % DET_WINDOW;
    if (d->win_count < DET_WINDOW) {
        d->win_count++;
        if (d->win_count < DET_WINDOW / 2) {
            return false;           /* not enough history yet */
        }
    }

    float raw = window_motion(d);
    d->motion = (d->motion == 0) ? raw : (EMA_ALPHA * raw + (1 - EMA_ALPHA) * d->motion);

    det_state_t prev = d->state;

    if (d->state == DET_CALIBRATING) {
        if (d->calib_start_ms == 0 && d->calib_n == 0) {
            d->calib_start_ms = now_ms;   /* first calibration after boot */
        }
        d->calib_n++;
        double delta = d->motion - d->calib_mean;
        d->calib_mean += delta / d->calib_n;
        d->calib_m2   += delta * (d->motion - d->calib_mean);

        if (now_ms - d->calib_start_ms >= d->calib_ms && d->calib_n > 10) {
            float sd   = (float)sqrt(d->calib_m2 / (d->calib_n - 1));
            float mean = (float)d->calib_mean;
            float thr  = mean + d->k_sigma * sd;
            if (thr < mean * MIN_MARGIN) {
                thr = mean * MIN_MARGIN;
            }
            d->baseline    = mean;
            d->threshold   = thr;
            d->above_count = 0;
            d->state       = DET_CLEAR;
        }
        return d->state != prev;
    }

    if (d->motion > d->threshold) {
        if (++d->above_count >= CONFIRM_FRAMES) {
            d->state = DET_MOTION;
            d->last_motion_ms = now_ms;
        }
    } else {
        d->above_count = 0;
        if (d->state == DET_MOTION && now_ms - d->last_motion_ms > d->hold_ms) {
            d->state = DET_CLEAR;
        }
    }
    return d->state != prev;
}
