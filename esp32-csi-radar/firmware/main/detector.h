/*
 * On-device CSI motion detector.
 *
 * Pure C with no ESP-IDF dependencies so it can be unit-tested on a PC.
 *
 * Pipeline per CSI frame (LLTF, 64 subcarriers, 20 MHz):
 *   1. amplitude |H_k| for the 52 data/pilot subcarriers (guards + DC dropped)
 *   2. median AGC normalisation: |H_k| / median(|H|) removes the receiver's
 *      automatic gain steps, which otherwise look like "motion"
 *   3. motion score = mean over subcarriers of the std-dev of the normalised
 *      amplitude across a 1 s sliding window, then EMA smoothed
 *   4. calibrated threshold = baseline_mean + K * baseline_std
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#define DET_NUM_SC   52   /* usable subcarriers out of 64 */
#define DET_WINDOW   50   /* frames in the sliding window (1 s at 50 Hz) */

typedef enum {
    DET_CALIBRATING = 0,
    DET_CLEAR,
    DET_MOTION,
} det_state_t;

typedef struct {
    /* configuration */
    float    k_sigma;
    uint32_t calib_ms;
    uint32_t hold_ms;

    /* sliding window of normalised amplitudes */
    float    win[DET_WINDOW][DET_NUM_SC];
    int      win_pos;
    int      win_count;

    /* outputs */
    float    motion;        /* smoothed motion score */
    float    threshold;     /* detection threshold */
    float    baseline;      /* calibrated quiet-room mean */
    det_state_t state;

    /* calibration (Welford) */
    uint32_t calib_start_ms;
    uint32_t calib_n;
    double   calib_mean;
    double   calib_m2;

    /* detection */
    int      above_count;
    uint32_t last_motion_ms;
} detector_t;

void  det_init(detector_t *d, float k_sigma, uint32_t calib_ms, uint32_t hold_ms);
void  det_start_calibration(detector_t *d, uint32_t now_ms);

/* Extract the 52 usable amplitudes from a raw ESP32 CSI buffer
 * (int8 pairs, imaginary first). Returns the number written (0 if too short). */
int   det_amplitudes(const int8_t *buf, int len, float out[DET_NUM_SC]);

/* Feed one raw CSI buffer. Returns true if the state changed. */
bool  det_update(detector_t *d, const int8_t *buf, int len, uint32_t now_ms);

/* 0..100 calibration progress, valid while state == DET_CALIBRATING */
int   det_calib_progress(const detector_t *d, uint32_t now_ms);
