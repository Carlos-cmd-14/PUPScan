/*
 * PUPScan pulse detection.
 *
 * Measures the flash rhythm of the instructor's screen from a camera feed and
 * reports the intervals between flashes. It never decodes data: it only times
 * brightness edges, which is what survives distance, blur and auto-exposure.
 *
 * How it copes with a real room:
 *  - the frame is split into a small block grid, and the blocks that change
 *    fastest over the capture window are the screen (a flashing screen changes
 *    far more than room light or a person shifting);
 *  - only those blocks feed the detector, so the phone does not need to frame
 *    the screen tightly;
 *  - brightness is compared against a local baseline rather than an absolute
 *    level, so auto-exposure and daylight drift do not swamp the flash;
 *  - the threshold follows the measured noise, so a dim, distant screen still
 *    crosses it while a quiet scene does not.
 *
 * NOTE ON AN ALTERNATIVE: an audio challenge (the instructor's page plays a
 * short tone sequence, the phone records it, the server matches the timing) is
 * the known fallback if camera detection proves unreliable in a real classroom.
 * A microphone samples at 44.1 kHz with no auto-exposure, so timing is far more
 * stable than camera luminance. It is deliberately not implemented; see
 * docs/pulse-verification.md.
 */
(function (global) {
  "use strict";

  const DEFAULTS = {
    minIntervalMs: 250,
    maxIntervalMs: 6000,
    minEdgeRate: 8,
    minExcursion: 1.2,
    expectedFlashMs: 350,
    noiseSigmaMultiplier: 2.5,
    hysteresisRatio: 0.45,
    blockGrid: [8, 6],
    trackingBlocks: 3,
    minOnsets: 3,
  };

  function median(values) {
    if (!values.length) return 0;
    const sorted = [...values].sort((a, b) => a - b);
    const middle = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
  }

  function robustSigma(values) {
    if (!values.length) return 0;
    const centre = median(values);
    return 1.4826 * median(values.map(value => Math.abs(value - centre)));
  }

  function medianFilter(values, window) {
    const half = Math.floor(window / 2);
    return values.map((value, index) => {
      const slice = values.slice(Math.max(0, index - half), Math.min(values.length, index + half + 1));
      return median(slice);
    });
  }

  function interpolateCrossing(previous, current, threshold) {
    const span = current.y - previous.y;
    if (!span) return current.t;
    const ratio = (threshold - previous.y) / span;
    return previous.t + Math.max(0, Math.min(1, ratio)) * (current.t - previous.t);
  }

  /** Splits one video frame into block luminances (0-255). */
  function sampleFrame(video, canvas, options) {
    const opts = Object.assign({}, DEFAULTS, options || {});
    const columns = opts.blockGrid[0];
    const rows = opts.blockGrid[1];
    if (!canvas) canvas = document.createElement("canvas");
    if (canvas.width !== 64) canvas.width = 64;
    if (canvas.height !== 48) canvas.height = 48;
    const context = canvas.getContext("2d", { willReadFrequently: true });
    context.drawImage(video, 0, 0, canvas.width, canvas.height);
    const { data } = context.getImageData(0, 0, canvas.width, canvas.height);
    const blockWidth = Math.floor(canvas.width / columns);
    const blockHeight = Math.floor(canvas.height / rows);
    const blocks = [];
    for (let row = 0; row < rows; row += 1) {
      for (let column = 0; column < columns; column += 1) {
        let sum = 0;
        let count = 0;
        for (let y = row * blockHeight; y < (row + 1) * blockHeight; y += 2) {
          for (let x = column * blockWidth; x < (column + 1) * blockWidth; x += 2) {
            const index = (y * canvas.width + x) * 4;
            sum += 0.299 * data[index] + 0.587 * data[index + 1] + 0.114 * data[index + 2];
            count += 1;
          }
        }
        blocks.push(count ? sum / count : 0);
      }
    }
    return blocks;
  }

  /**
   * Ranks blocks by how sharply they change, not by how far they drift.
   * Each block is scored against its own noise, so a slow swing of room light
   * cannot outscore a screen flashing on and off, and a noisy sensor cannot
   * drown the ranking either.
   */
  function rankChangingBlocks(frames) {
    const blockCount = frames[0].blocks.length;
    const scores = new Array(blockCount).fill(0);
    for (let block = 0; block < blockCount; block += 1) {
      const steps = [];
      for (let index = 1; index < frames.length; index += 1) {
        steps.push(frames[index].blocks[block] - frames[index - 1].blocks[block]);
      }
      if (!steps.length) continue;
      const noise = Math.max(0.75, 2.5 * robustSigma(steps));
      let score = 0;
      for (const step of steps) score += Math.max(0, Math.abs(step) - noise);
      scores[block] = score;
    }
    return scores
      .map((score, block) => ({ block, score }))
      .sort((left, right) => right.score - left.score);
  }

  function seriesForBlocks(frames, blocks) {
    return frames.map(frame => ({
      t: frame.t,
      y: blocks.reduce((total, block) => total + frame.blocks[block], 0) / blocks.length,
    }));
  }

  function detectOnSeries(series, opts) {
    const times = series.map(sample => sample.t);
    const raw = series.map(sample => sample.y);
    // Smoothing helps at 30 fps and hurts below about 20 fps, where three frames
    // span a large part of a flash: on a slow or dim phone it rounds the edge off
    // and the flash gets missed.
    const gaps = times.slice(1).map((time, index) => time - times[index]);
    const frameMs = gaps.length ? median(gaps) : 33;
    const values = frameMs < 50 ? medianFilter(raw, 3) : raw;
    const centre = median(values);
    const rates = values.map((value, index) => {
      if (index === 0) return 0;
      const seconds = (times[index] - times[index - 1]) / 1000;
      return seconds > 0 ? (value - values[index - 1]) / seconds : 0;
    });
    const sigma = robustSigma(rates.slice(1));
    const threshold = Math.max(opts.minEdgeRate, opts.noiseSigmaMultiplier * sigma);
    const flashMs = Number.isFinite(opts.expectedFlashMs) ? opts.expectedFlashMs : 350;
    const shortestPulse = Math.max(120, flashMs * 0.45);
    const longestPulse = flashMs * 1.9;

    const onsets = [];
    const amplitudes = [];
    let state = "idle";
    let riseIndex = -1;
    let riseTime = 0;
    for (let i = 1; i < rates.length; i += 1) {
      if (state === "idle" && rates[i] > threshold) {
        state = "rising";
        riseIndex = i;
        riseTime = times[i];
      } else if (state === "rising" && rates[i] < -threshold) {
        const heldMs = times[i] - riseTime;
        let low = Infinity;
        let high = -Infinity;
        for (let j = riseIndex; j <= i; j += 1) {
          low = Math.min(low, values[j]);
          high = Math.max(high, values[j]);
        }
        const excursion = high - low;
        const shaped = heldMs >= shortestPulse && heldMs <= longestPulse;
        if (shaped && excursion >= opts.minExcursion) {
          onsets.push(Math.round(riseTime));
          amplitudes.push(Math.round(excursion * 10) / 10);
        }
        state = "idle";
      } else if (state === "rising" && times[i] - riseTime > longestPulse) {
        state = "idle";
      }
    }

    const intervals = [];
    for (let i = 1; i < onsets.length; i += 1) {
      const gap = onsets[i] - onsets[i - 1];
      if (gap >= opts.minIntervalMs && gap <= opts.maxIntervalMs) intervals.push(gap);
    }
    return {
      intervals,
      onsetCount: onsets.length,
      amplitudes,
      centre: Math.round(centre * 10) / 10,
      threshold: Math.round(threshold * 10) / 10,
      sigma: Math.round(sigma * 100) / 100,
    };
  }

  /**
   * frames: [{t: milliseconds, blocks: [luminance per block]}] in capture order.
   * Accepts [{t, y}] too, for a single series.
   */
  function detectIntervals(frames, options) {
    const opts = Object.assign({}, DEFAULTS, options || {});
    if (!Array.isArray(frames) || frames.length < 8) {
      return { intervals: [], confidence: 0, reason: "too-few-samples", tracked: [] };
    }
    const ordered = frames
      .filter(frame => frame && Number.isFinite(frame.t))
      .sort((left, right) => left.t - right.t);
    if (ordered.length < 8) {
      return { intervals: [], confidence: 0, reason: "too-few-samples", tracked: [] };
    }
    const hasBlocks = Array.isArray(ordered[0].blocks);
    if (!hasBlocks) {
      const result = detectOnSeries(ordered.map(frame => ({ t: frame.t, y: frame.y })), opts);
      return Object.assign({ confidence: result.onsetCount >= opts.minOnsets ? 1 : 0,
                             reason: result.onsetCount >= opts.minOnsets ? "ok" : "no-flashes-detected",
                             tracked: [] }, result);
    }
    const ranked = rankChangingBlocks(ordered);
    const tracked = ranked.slice(0, opts.trackingBlocks).map(item => item.block);
    const result = detectOnSeries(seriesForBlocks(ordered, tracked), opts);
    const enough = result.onsetCount >= opts.minOnsets;
    return Object.assign({
      confidence: enough ? Math.min(1, 0.4 + 0.2 * result.onsetCount) : 0,
      reason: enough ? "ok" : "no-flashes-detected",
      tracked,
      changeScores: ranked.slice(0, 5).map(item => Math.round(item.score)),
    }, result);
  }

  /**
   * Looks for the challenge pattern anywhere inside the observed intervals.
   * Tolerance is deliberately generous: a near miss must fall to review, never
   * to a rejection, and never the other way round.
   */
  function matchPattern(observed, pattern, toleranceMs) {
    const tolerance = Number.isFinite(toleranceMs) ? toleranceMs : 90;
    if (!Array.isArray(observed) || !Array.isArray(pattern) || !pattern.length) {
      return { matched: false, error: null, offset: -1 };
    }
    if (observed.length < pattern.length) {
      return { matched: false, error: null, offset: -1, reason: "too-few-intervals" };
    }
    let best = { matched: false, error: Infinity, offset: -1 };
    for (let offset = 0; offset + pattern.length <= observed.length; offset += 1) {
      let worst = 0;
      for (let i = 0; i < pattern.length; i += 1) {
        worst = Math.max(worst, Math.abs(observed[offset + i] - pattern[i]));
      }
      if (worst < best.error) best = { matched: worst <= tolerance, error: worst, offset };
    }
    return best;
  }

  global.PulseDetector = {
    DEFAULTS,
    detectIntervals,
    matchPattern,
    sampleFrame,
  };
})(typeof window !== "undefined" ? window : globalThis);
