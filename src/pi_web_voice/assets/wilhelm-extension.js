/* Wilhelm Künstlich — Voice Control, Streaming Local TTS & Host Services Extension for Pi Web */
(() => {
  if (window.__wkExtensionLoaded) return;
  window.__wkExtensionLoaded = true;

  const CONTINUOUS_MODE_KEY = "wk_continuous_mode_v1";

  function readContinuousPref() {
    try {
      return window.sessionStorage?.getItem(CONTINUOUS_MODE_KEY) === "1";
    } catch (e) {
      return false;
    }
  }

  function saveContinuousPref(enabled) {
    try {
      if (!window.sessionStorage) return;
      if (enabled) window.sessionStorage.setItem(CONTINUOUS_MODE_KEY, "1");
      else window.sessionStorage.removeItem(CONTINUOUS_MODE_KEY);
    } catch (e) {}
  }

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function apiJson(url, { method = "GET", body, cache } = {}) {
    const init = { method };
    if (cache) init.cache = cache;
    if (body !== undefined) {
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify(body);
    }
    const res = await fetch(url, init);
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }

  async function withBusy(btn, fn) {
    if (btn && btn.disabled) return;
    if (btn) btn.disabled = true;
    try {
      await fn();
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function populateSelect(selectEl, choices, selectedValue) {
    if (!selectEl) return;
    selectEl.innerHTML = "";
    for (const item of choices || []) {
      const opt = document.createElement("option");
      opt.value = item.value;
      opt.textContent = item.label;
      if (item.value === selectedValue) opt.selected = true;
      selectEl.appendChild(opt);
    }
  }

  // =========================================================================
  // 1. Sentence splitter (mirrors speech/text.py for low-latency streaming)
  // =========================================================================
  const ABBREV_RE =
    /(?:^|[\s(])(?:Mr|Mrs|Ms|Dr|Prof|Jr|Sr|St|vs|etc|e\.g|i\.e|Fig|No|Nr|z\.B|d\.h|u\.a|bzw|ca|S|Abs|т\.е|т\.д|т\.п|г|гг|др|см|стр)\.$/i;

  class SentenceSplitter {
    constructor() {
      this._buf = "";
    }

    feed(delta) {
      if (!delta) return [];
      this._buf += delta;
      const out = [];
      while (true) {
        const idx = this._findSplit(this._buf);
        if (idx === -1) break;
        const piece = this._buf.slice(0, idx).trim();
        this._buf = this._buf.slice(idx).replace(/^\s+/, "");
        if (piece) out.push(piece);
      }
      return out;
    }

    flush() {
      const piece = this._buf.trim();
      this._buf = "";
      return piece ? [piece] : [];
    }

    reset() {
      this._buf = "";
    }

    _findSplit(text) {
      const candidates = [];
      const para = text.indexOf("\n\n");
      if (para !== -1 && para > 0) candidates.push(para + 2);
      const blockRe = /\n(?=[ \t]{0,3}(?:#{1,6}[ \t]|[-*+][ \t]|\d+[.)][ \t]|>|`{3}|~{3}))/g;
      let bm;
      while ((bm = blockRe.exec(text)) !== null) {
        if (bm.index > 0 && text.slice(0, bm.index).trim()) {
          candidates.push(bm.index + 1);
          break;
        }
      }
      const re = /[.!?…]+["')\]»”]*(\s+|$)/g;
      let m;
      while ((m = re.exec(text)) !== null) {
        if (!m[1]) continue;
        const end = m.index + m[0].length;
        const candidate = text.slice(0, m.index + m[0].trimEnd().length);
        if (candidate.length < 3 || ABBREV_RE.test(candidate)) continue;
        candidates.push(end);
        break;
      }
      if (!candidates.length) return -1;
      return Math.min(...candidates);
    }
  }

  // =========================================================================
  // 2. Prefetched Local TTS Queue + Streaming Replay + 10-Audio LRU Cache
  // =========================================================================
  const REPLAY_CACHE_MAX = 10;
  const REPLAY_CACHE_MAX_ITEM_BYTES = 20 * 1024 * 1024;

  function buildWavBlobFromPcmChunks(chunks, totalBytes, sampleRate, channels, sampleWidth) {
    const header = new ArrayBuffer(44);
    const view = new DataView(header);
    const writeStr = (offset, str) => {
      for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i));
    };
    const safeRate = Math.max(1, Number(sampleRate) || 22050);
    const safeCh = Math.max(1, Number(channels) || 1);
    const safeWidth = Math.max(1, Number(sampleWidth) || 2);
    const byteRate = safeRate * safeCh * safeWidth;
    const blockAlign = safeCh * safeWidth;
    writeStr(0, "RIFF");
    view.setUint32(4, 36 + totalBytes, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true); // PCM
    view.setUint16(22, safeCh, true);
    view.setUint32(24, safeRate, true);
    view.setUint32(28, byteRate, true);
    view.setUint16(32, blockAlign, true);
    view.setUint16(34, safeWidth * 8, true);
    writeStr(36, "data");
    view.setUint32(40, totalBytes, true);
    return new Blob([header, ...chunks], { type: "audio/wav" });
  }

  class TtsQueue {
    constructor(onStatus, onPlaybackChange) {
      this._onStatus = onStatus || (() => {});
      this._onPlaybackChange = onPlaybackChange || (() => {});
      this._queue = [];
      this._playing = false;
      this._muted = false;
      this._enabled = true;
      this._currentAudio = null;
      this._currentUrl = null;
      this._streamState = null;
      this._resolveCurrentPlay = null;
      this._controllers = new Set();
      this._replayCache = new Map();
      this._generation = 0;
      this._drainId = 0;
      this._fallbackLang = "en";
      this._voiceChoice = "en";
    }

    setConfig({ enabled, voiceChoice, fallbackLang }) {
      if (typeof enabled === "boolean") {
        this._enabled = enabled;
        if (!enabled) this.clear();
      }
      if (typeof voiceChoice === "string") this._voiceChoice = voiceChoice;
      if (typeof fallbackLang === "string" && fallbackLang) this._fallbackLang = fallbackLang;
    }

    get isPlaying() {
      if (!this._playing || this._muted) return false;
      if (this._currentAudio && !this._currentAudio.paused) return true;
      if (this._streamState && !this._streamState.cancelled) return true;
      return false;
    }

    get hasActiveOrQueued() {
      return this._playing || this._queue.length > 0;
    }

    get replayCacheSize() {
      return this._replayCache.size;
    }

    _getCachedReplay(key) {
      if (!key || !this._replayCache.has(key)) return null;
      const blob = this._replayCache.get(key);
      this._replayCache.delete(key);
      this._replayCache.set(key, blob);
      return blob;
    }

    _putCachedReplay(key, blob) {
      if (!key || !blob) return;
      if (typeof blob.size === "number" && blob.size > REPLAY_CACHE_MAX_ITEM_BYTES) return;
      if (this._replayCache.has(key)) {
        this._replayCache.delete(key);
      }
      this._replayCache.set(key, blob);
      while (this._replayCache.size > REPLAY_CACHE_MAX) {
        const oldestKey = this._replayCache.keys().next().value;
        this._replayCache.delete(oldestKey);
      }
    }

    enqueue(text, fallbackLang, { force = false } = {}) {
      if (!force && !this._enabled) return;
      const trimmed = String(text || "").trim();
      if (!trimmed) return;
      const item = {
        gen: this._generation,
        force,
        text: trimmed,
        blobPromise: this._fetchAudio(trimmed, fallbackLang || this._fallbackLang),
      };
      this._queue.push(item);
      this._onPlaybackChange();
      if (!this._playing && !this._muted) void this._drain();
    }

    replay(sentences, fallbackLang) {
      this.clear();
      for (const s of sentences || []) {
        this.enqueue(s, fallbackLang, { force: true });
      }
    }

    replayStream(text, fallbackLang, { cacheKey } = {}) {
      const trimmed = String(text || "").trim();
      if (!trimmed) return false;
      this.clear();
      const gen = this._generation;
      const drainId = ++this._drainId;
      this._playing = true;
      this._onPlaybackChange();

      const cached = this._getCachedReplay(cacheKey);
      if (cached) {
        void (async () => {
          try {
            await this._playBlob(cached, gen, true);
          } finally {
            if (this._drainId === drainId) {
              this._playing = false;
              this._onPlaybackChange();
              if (!this._muted && this._queue.length) void this._drain();
              else if (!this._muted) this._onStatus("Ready");
            }
          }
        })();
        return true;
      }

      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      if (ctrl) this._controllers.add(ctrl);
      this._onStatus("Synthesizing…");

      void (async () => {
        try {
          const res = await fetch("/wk/api/tts/stream", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            signal: ctrl ? ctrl.signal : undefined,
            body: JSON.stringify({
              text: trimmed,
              voice: this._voiceChoice,
              fallback_language: fallbackLang || this._fallbackLang,
            }),
          });
          if (gen !== this._generation || this._drainId !== drainId) return;
          if (res.status === 204 || !res.ok) return;
          const detected = res.headers?.get?.("X-Detected-Language");
          if (detected) this._fallbackLang = detected;

          const ct = String(res.headers?.get?.("Content-Type") || "").toLowerCase();
          const AudioCtx = window.AudioContext || window.webkitAudioContext;
          if (
            ct.includes("audio/pcm") &&
            res.body &&
            typeof res.body.getReader === "function" &&
            typeof AudioCtx === "function"
          ) {
            await this._streamPcmResponse(res, AudioCtx, { gen, drainId, cacheKey });
            return;
          }

          const blob = await res.blob();
          if (gen !== this._generation || this._drainId !== drainId || !blob) return;
          this._putCachedReplay(cacheKey, blob);
          await this._playBlob(blob, gen, true);
        } catch (e) {
          // Aborted or network failure — stop cleanly without caching partial audio.
        } finally {
          if (ctrl) this._controllers.delete(ctrl);
          if (this._drainId === drainId) {
            this._playing = false;
            this._onPlaybackChange();
            if (!this._muted && this._queue.length) void this._drain();
            else if (!this._muted) this._onStatus("Ready");
          }
        }
      })();
      return true;
    }

    async _streamPcmResponse(res, AudioCtx, { gen, drainId, cacheKey }) {
      const sampleRate = Number(res.headers?.get?.("X-Audio-Sample-Rate")) || 22050;
      const channels = Math.max(1, Number(res.headers?.get?.("X-Audio-Channels")) || 1);
      const sampleWidth = Math.max(1, Number(res.headers?.get?.("X-Audio-Sample-Width")) || 2);
      const frameBytes = channels * sampleWidth;

      const ctx = new AudioCtx();
      if (ctx.state === "suspended" && typeof ctx.resume === "function") {
        ctx.resume().catch(() => {});
      }
      const reader = res.body.getReader();
      let resolveDone = null;
      const streamState = {
        ctx,
        reader,
        sources: new Set(),
        cancelled: false,
        resolveDone: null,
      };
      this._streamState = streamState;

      const pcmChunks = [];
      let totalBytes = 0;
      let carry = new Uint8Array(0);
      let nextStartTime = Number(ctx.currentTime || 0);
      let startedSpeaking = false;
      let pendingSources = 0;
      let readFinished = false;
      let streamCompleted = false;

      const donePromise = new Promise((resolve) => {
        resolveDone = resolve;
        streamState.resolveDone = resolve;
      });
      const maybeFinishPlayback = () => {
        if (streamState.cancelled || (readFinished && pendingSources === 0)) {
          if (resolveDone) {
            const r = resolveDone;
            resolveDone = null;
            streamState.resolveDone = null;
            r();
          }
        }
      };

      try {
        while (true) {
          if (streamState.cancelled || gen !== this._generation || this._drainId !== drainId) {
            try {
              await reader.cancel();
            } catch (e) {}
            return;
          }
          const { value, done } = await reader.read();
          if (done) {
            streamCompleted = !streamState.cancelled && gen === this._generation && this._drainId === drainId;
            readFinished = true;
            break;
          }
          if (!value || !value.byteLength) continue;
          if (streamState.cancelled || gen !== this._generation || this._drainId !== drainId) {
            try {
              await reader.cancel();
            } catch (e) {}
            return;
          }

          const chunkBytes =
            value instanceof Uint8Array
              ? value
              : new Uint8Array(value.buffer || value, value.byteOffset || 0, value.byteLength);
          const copy = chunkBytes.slice();
          pcmChunks.push(copy);
          totalBytes += copy.byteLength;

          let merged;
          if (carry.byteLength > 0) {
            merged = new Uint8Array(carry.byteLength + copy.byteLength);
            merged.set(carry, 0);
            merged.set(copy, carry.byteLength);
          } else {
            merged = copy;
          }
          const alignedLen = merged.byteLength - (merged.byteLength % frameBytes);
          carry = alignedLen < merged.byteLength ? merged.slice(alignedLen) : new Uint8Array(0);
          if (alignedLen <= 0) continue;

          const frameCount = alignedLen / frameBytes;
          const audioBuf = ctx.createBuffer(channels, frameCount, sampleRate);
          const dv = new DataView(merged.buffer, merged.byteOffset, alignedLen);
          for (let ch = 0; ch < channels; ch++) {
            const channelData = audioBuf.getChannelData(ch);
            for (let i = 0; i < frameCount; i++) {
              const byteOff = (i * channels + ch) * sampleWidth;
              if (sampleWidth === 2) {
                channelData[i] = dv.getInt16(byteOff, true) / 32768.0;
              } else {
                channelData[i] = (dv.getUint8(byteOff) - 128) / 128.0;
              }
            }
          }

          const src = ctx.createBufferSource();
          src.buffer = audioBuf;
          src.connect(ctx.destination);
          streamState.sources.add(src);
          pendingSources += 1;
          src.onended = () => {
            streamState.sources.delete(src);
            pendingSources = Math.max(0, pendingSources - 1);
            maybeFinishPlayback();
          };
          const now = Number(ctx.currentTime || 0);
          const startAt = Math.max(now, nextStartTime);
          nextStartTime = startAt + Number(audioBuf.duration || frameCount / sampleRate);
          src.start(startAt);

          if (!startedSpeaking) {
            startedSpeaking = true;
            this._onStatus("Speaking…");
            this._onPlaybackChange();
          }
        }

        if (streamCompleted && totalBytes > 0) {
          const wavBlob = buildWavBlobFromPcmChunks(
            pcmChunks,
            totalBytes,
            sampleRate,
            channels,
            sampleWidth
          );
          this._putCachedReplay(cacheKey, wavBlob);
        }
        maybeFinishPlayback();
        await donePromise;
      } finally {
        if (this._streamState === streamState) {
          this._stopStreamState(streamState);
          this._streamState = null;
        }
      }
    }

    _stopStreamState(streamState) {
      if (!streamState) return;
      streamState.cancelled = true;
      try {
        streamState.reader?.cancel?.()?.catch?.(() => {});
      } catch (e) {}
      for (const src of streamState.sources) {
        try {
          src.onended = null;
          src.stop();
        } catch (e) {}
      }
      streamState.sources.clear();
      try {
        streamState.ctx?.close?.();
      } catch (e) {}
      if (streamState.resolveDone) {
        const r = streamState.resolveDone;
        streamState.resolveDone = null;
        r();
      }
    }

    playBlobNow(blob) {
      if (!blob) return;
      this.clear();
      this._queue.push({
        gen: this._generation,
        force: true,
        text: "",
        blobPromise: Promise.resolve(blob),
      });
      void this._drain();
    }

    mute() {
      this._muted = true;
      if (this._currentAudio) {
        try {
          this._currentAudio.pause();
        } catch (e) {}
      }
      if (this._streamState?.ctx?.suspend) {
        try {
          this._streamState.ctx.suspend().catch?.(() => {});
        } catch (e) {}
      }
      this._onPlaybackChange();
    }

    unmute() {
      if (!this._muted) return;
      this._muted = false;
      if (this._streamState?.ctx?.resume && !this._streamState.cancelled) {
        try {
          this._streamState.ctx.resume().catch?.(() => {});
        } catch (e) {}
        this._onPlaybackChange();
        return;
      }
      if (this._currentAudio && this._currentAudio.paused && !this._currentAudio.ended) {
        this._currentAudio.play().catch(() => {});
        this._onPlaybackChange();
        return;
      }
      if (!this._playing && this._queue.length) void this._drain();
      this._onPlaybackChange();
    }

    clear() {
      this._generation += 1;
      this._drainId += 1;
      this._queue.length = 0;
      for (const ctrl of this._controllers) {
        try {
          ctrl.abort();
        } catch (e) {}
      }
      this._controllers.clear();
      this._stopCurrentAudio();
      this._playing = false;
      this._onPlaybackChange();
    }

    _stopCurrentAudio() {
      const resolvePlay = this._resolveCurrentPlay;
      this._resolveCurrentPlay = null;
      if (this._streamState) {
        const st = this._streamState;
        this._streamState = null;
        this._stopStreamState(st);
      }
      if (this._currentAudio) {
        try {
          this._currentAudio.pause();
          this._currentAudio.src = "";
        } catch (e) {}
        this._currentAudio = null;
      }
      if (this._currentUrl) {
        try {
          URL.revokeObjectURL(this._currentUrl);
        } catch (e) {}
        this._currentUrl = null;
      }
      if (resolvePlay) resolvePlay();
    }

    async _fetchAudio(text, fallbackLang) {
      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      if (ctrl) this._controllers.add(ctrl);
      try {
        const res = await fetch("/wk/api/tts/synthesize", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: ctrl ? ctrl.signal : undefined,
          body: JSON.stringify({
            text,
            voice: this._voiceChoice,
            fallback_language: fallbackLang,
          }),
        });
        if (res.status === 204 || !res.ok) return null;
        const detected = res.headers.get("X-Detected-Language");
        if (detected) this._fallbackLang = detected;
        return await res.blob();
      } catch (e) {
        return null;
      } finally {
        if (ctrl) this._controllers.delete(ctrl);
      }
    }

    async _drain() {
      if (this._playing) return;
      const drainId = ++this._drainId;
      this._playing = true;
      this._onPlaybackChange();
      const startGen = this._generation;
      try {
        while (
          this._queue.length &&
          this._generation === startGen &&
          this._drainId === drainId
        ) {
          if (this._muted) break;
          const item = this._queue.shift();
          if (!item || item.gen !== this._generation) continue;
          if (!item.force && !this._enabled) continue;
          const blob = await item.blobPromise;
          if (!blob || item.gen !== this._generation || this._drainId !== drainId) continue;
          if (!item.force && !this._enabled) continue;
          if (this._muted) {
            this._queue.unshift({
              gen: item.gen,
              force: item.force,
              text: item.text,
              blobPromise: Promise.resolve(blob),
            });
            break;
          }
          await this._playBlob(blob, startGen, item.force);
        }
      } finally {
        if (this._drainId === drainId) {
          this._playing = false;
          this._onPlaybackChange();
          if (!this._muted && !this._queue.length) this._onStatus("Ready");
        }
      }
    }

    _playBlob(blob, gen, force) {
      return new Promise((resolve) => {
        if (gen !== this._generation || (!force && !this._enabled)) {
          resolve();
          return;
        }
        this._stopCurrentAudio();
        const url = URL.createObjectURL(blob);
        const audio = new Audio(url);
        this._currentAudio = audio;
        this._currentUrl = url;
        this._onStatus("Speaking…");
        this._onPlaybackChange();

        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          audio.removeEventListener?.("ended", finish);
          audio.removeEventListener?.("error", finish);
          if (this._resolveCurrentPlay === finish) this._resolveCurrentPlay = null;
          if (this._currentAudio === audio) this._stopCurrentAudio();
          resolve();
        };
        this._resolveCurrentPlay = finish;
        audio.addEventListener("ended", finish, { once: true });
        audio.addEventListener("error", finish, { once: true });
        audio.play().catch(finish);
      });
    }
  }

  // =========================================================================
  // 3. Hands-free Continuous VAD Monitor (1.2s Pre-Roll + Barge-In Margin)
  // =========================================================================
  const VAD_CFG = {
    TICK_MS: 50,
    CALIBRATE_MS: 300,
    START_HOLD_MS: 140,
    SILENCE_MS: 1000,
    PRE_SEND_MS: 250,
    SEND_COOLDOWN_MS: 650,
    PLAYBACK_GRACE_MS: 400,
    BARGE_IN_HOLD_MS: 240,
    BARGE_IN_MARGIN_DB: 6,
    PRE_ROLL_MS: 1200,
    RECORD_TAIL_MS: 200,
    MIN_NOISE_DB: -75,
    MAX_NOISE_DB: -35,
    MIN_THRESHOLD_DB: -50,
    MAX_THRESHOLD_DB: -22,
    NOISE_MARGIN_DB: 14,
  };

  class ContinuousVad {
    constructor({ isRecording, isBusy, usesPreRoll, isPlaying, onSpeechStart, onSpeechEnd, onStatus }) {
      this._isRecording = isRecording;
      this._isBusy = isBusy || (() => false);
      this._usesPreRoll = usesPreRoll;
      this._isPlaying = isPlaying;
      this._onSpeechStart = onSpeechStart;
      this._onSpeechEnd = onSpeechEnd;
      this._onStatus = onStatus;
      this._active = false;
      this._startPromise = null;
      this._startToken = 0;
      this._stream = null;
      this._ctx = null;
      this._source = null;
      this._analyser = null;
      this._preRollStream = null;
      this._buf = null;
      this._timer = null;
      this._resumeHandler = null;
      this._resetTracking(0);
    }

    get active() {
      return this._active;
    }

    get preRollStream() {
      return this._preRollStream;
    }

    _resetTracking(now) {
      this._noiseDb = -60;
      this._thresholdDb = -46;
      this._calibratedUntil = now + VAD_CFG.CALIBRATE_MS;
      this._calibrateMinDb = null;
      this._voicedSince = 0;
      this._lastVoicedAt = now;
      this._lastPlaybackAt = -1e9;
      this._playbackActive = false;
      this._recordingStartedAt = 0;
      this._hadVoice = false;
      this._cooldownUntil = 0;
    }

    onSessionChanged() {
      if (!this._active || this._isRecording()) return;
      this._cooldownUntil = 0;
      this._lastPlaybackAt = -1e9;
      this._playbackActive = false;
      this._calibrateMinDb = null;
      this._calibratedUntil = 0;
      this._voicedSince = 0;
      this._hadVoice = false;
    }

    onRecordingStart(fromContinuous) {
      const now = performance.now();
      this._recordingStartedAt = now;
      this._hadVoice = Boolean(fromContinuous);
      this._lastVoicedAt = now;
    }

    onManualStop() {
      if (!this._active) return;
      this._hadVoice = false;
      this._voicedSince = 0;
      this._cooldownUntil = performance.now() + VAD_CFG.SEND_COOLDOWN_MS;
    }

    async start() {
      if (this._active) return true;
      if (this._startPromise) return this._startPromise;
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        this._onStatus("Mic API unavailable");
        return false;
      }
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) {
        this._onStatus("Web Audio API unavailable");
        return false;
      }

      const token = ++this._startToken;
      const promise = (async () => {
        let stream = null;
        let ctx = null;
        let source = null;
        let committed = false;
        try {
          stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
          });
          if (token !== this._startToken) return false;

          ctx = new AudioCtx();
          source = ctx.createMediaStreamSource(stream);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 1024;
          analyser.smoothingTimeConstant = 0;
          source.connect(analyser);

          let preRollStream = null;
          if (typeof ctx.createDelay === "function" && typeof ctx.createMediaStreamDestination === "function") {
            const delay = ctx.createDelay((VAD_CFG.PRE_ROLL_MS + 100) / 1000);
            delay.delayTime.value = VAD_CFG.PRE_ROLL_MS / 1000;
            const dest = ctx.createMediaStreamDestination();
            source.connect(delay);
            delay.connect(dest);
            preRollStream = dest.stream;
          }
          if (ctx.state === "suspended" && typeof ctx.resume === "function") {
            try {
              await ctx.resume();
            } catch (e) {}
          }
          if (token !== this._startToken) return false;

          this._stream = stream;
          this._ctx = ctx;
          this._source = source;
          this._analyser = analyser;
          this._preRollStream = preRollStream;
          this._buf = new Float32Array(analyser.fftSize);
          this._resetTracking(performance.now());
          this._active = true;
          committed = true;
          this._timer = window.setInterval(() => this._tick(), VAD_CFG.TICK_MS);
          this._attachResumeListener(ctx);
          this._onStatus("Continuous listening on");
          return true;
        } catch (err) {
          if (token === this._startToken) this._onStatus(`Continuous mic error: ${err?.message || err}`);
          return false;
        } finally {
          if (!committed) {
            if (stream) {
              try {
                stream.getTracks().forEach((t) => t.stop());
              } catch (e) {}
            }
            try {
              source?.disconnect();
            } catch (e) {}
            try {
              ctx?.close?.();
            } catch (e) {}
          }
        }
      })();
      this._startPromise = promise;
      try {
        return await promise;
      } finally {
        if (this._startPromise === promise) this._startPromise = null;
      }
    }

    _attachResumeListener(ctx) {
      this._clearResumeListener();
      if (ctx?.state !== "suspended" || typeof ctx.resume !== "function") return;
      const resume = () => {
        if (!this._active || this._ctx !== ctx || ctx.state !== "suspended") {
          this._clearResumeListener();
          return;
        }
        ctx.resume().catch(() => {}).finally(() => {
          if (ctx.state !== "suspended") this._clearResumeListener();
        });
      };
      this._resumeHandler = resume;
      window.addEventListener?.("pointerdown", resume);
      window.addEventListener?.("keydown", resume);
    }

    _clearResumeListener() {
      if (!this._resumeHandler) return;
      window.removeEventListener?.("pointerdown", this._resumeHandler);
      window.removeEventListener?.("keydown", this._resumeHandler);
      this._resumeHandler = null;
    }

    stop() {
      if (!this._active && !this._startPromise) return;
      this._startToken += 1;
      this._startPromise = null;
      if (!this._active) return;
      this._active = false;
      this._clearResumeListener();
      if (this._timer !== null) {
        window.clearInterval(this._timer);
        this._timer = null;
      }
      try {
        this._source?.disconnect();
      } catch (e) {}
      try {
        this._stream?.getTracks().forEach((t) => t.stop());
      } catch (e) {}
      try {
        this._ctx?.close();
      } catch (e) {}
      this._stream = null;
      this._ctx = null;
      this._source = null;
      this._analyser = null;
      this._preRollStream = null;
      this._buf = null;
      this._onStatus("Continuous listening off");
    }

    _tick() {
      if (!this._active || !this._analyser || !this._buf) return;
      const now = performance.now();
      this._analyser.getFloatTimeDomainData(this._buf);
      let sum = 0;
      for (let i = 0; i < this._buf.length; i++) sum += this._buf[i] * this._buf[i];
      const db = 20 * Math.log10(Math.max(Math.sqrt(sum / this._buf.length), 1e-8));

      if (this._isRecording()) {
        const voiceThreshold = this._thresholdDb - 4;
        const silenceMs = this._usesPreRoll()
          ? Math.max(VAD_CFG.SILENCE_MS, VAD_CFG.PRE_ROLL_MS + VAD_CFG.RECORD_TAIL_MS)
          : VAD_CFG.SILENCE_MS;
        if (db > voiceThreshold) {
          this._hadVoice = true;
          this._lastVoicedAt = now;
        } else if (
          this._hadVoice &&
          now - this._lastVoicedAt >= silenceMs &&
          now - this._recordingStartedAt >= VAD_CFG.PRE_SEND_MS
        ) {
          this._hadVoice = false;
          this._cooldownUntil = now + VAD_CFG.SEND_COOLDOWN_MS;
          this._voicedSince = 0;
          this._onSpeechEnd();
        }
        return;
      }

      if (this._isBusy()) {
        this._voicedSince = 0;
        return;
      }

      if (now < this._cooldownUntil) return;

      const playing = this._isPlaying();
      if (playing !== this._playbackActive) {
        this._playbackActive = playing;
        this._voicedSince = 0;
      }
      if (playing) {
        this._lastPlaybackAt = now;
        this._calibrateMinDb = null;
      } else if (now - this._lastPlaybackAt < VAD_CFG.PLAYBACK_GRACE_MS) {
        this._calibrateMinDb =
          this._calibrateMinDb === null ? db : Math.min(this._calibrateMinDb, db);
        this._voicedSince = 0;
        return;
      }

      if (!playing && now < this._calibratedUntil) {
        this._calibrateMinDb =
          this._calibrateMinDb === null ? db : Math.min(this._calibrateMinDb, db);
        this._voicedSince = 0;
        return;
      }
      if (!playing && this._calibrateMinDb !== null) {
        this._noiseDb = clamp(this._calibrateMinDb, VAD_CFG.MIN_NOISE_DB, VAD_CFG.MAX_NOISE_DB);
        this._thresholdDb = clamp(
          this._noiseDb + VAD_CFG.NOISE_MARGIN_DB,
          VAD_CFG.MIN_THRESHOLD_DB,
          VAD_CFG.MAX_THRESHOLD_DB
        );
        this._calibrateMinDb = null;
      }

      const thresh = playing ? this._thresholdDb + VAD_CFG.BARGE_IN_MARGIN_DB : this._thresholdDb;
      const hold = playing ? VAD_CFG.BARGE_IN_HOLD_MS : VAD_CFG.START_HOLD_MS;
      const voiced = db > thresh;

      if (!playing && (!voiced || !this._voicedSince)) {
        const alpha = db < this._noiseDb ? 0.25 : 0.01;
        this._noiseDb = clamp(
          this._noiseDb + (db - this._noiseDb) * alpha,
          VAD_CFG.MIN_NOISE_DB,
          VAD_CFG.MAX_NOISE_DB
        );
        this._thresholdDb = clamp(
          this._noiseDb + VAD_CFG.NOISE_MARGIN_DB,
          VAD_CFG.MIN_THRESHOLD_DB,
          VAD_CFG.MAX_THRESHOLD_DB
        );
      }

      if (voiced) {
        if (!this._voicedSince) this._voicedSince = now;
        this._lastVoicedAt = now;
        if (now - this._voicedSince >= hold) {
          this._voicedSince = 0;
          this._onSpeechStart();
        }
      } else if (this._voicedSince && now - this._lastVoicedAt > 200) {
        this._voicedSince = 0;
      }
    }
  }

  // =========================================================================
  // 4. Shared Runtime State + Pi Web Adapter (EventSource & Fetch hooks)
  // =========================================================================
  const state = {
    activeSessionId: null,
    activeSessionCwd: null,
    activeEventSource: null,
    isStreaming: false,
    recording: false,
    startingRecording: false,
    recordingStartToken: 0,
    transcribing: false,
    recordingUsesPreRoll: false,
    speakEnabled: true,
    conciseVoice: false,
    bargeInMode: "steer",
    suppressTtsUntilNextMessage: false,
    voiceChoice: "en",
    languageChoice: "en",
    engineLanguages: ["en", "de", "ru"],
    fallbackLang: "en",
    sttLoaded: false,
    lastAssistantText: "",
    lastSpokenText: "",
    turnAssistantText: "",
    turnHasSpoken: false,
    compressGen: 0,
    compressAbortCtrl: null,
    currentAssistantBuffer: "",
    splitter: new SentenceSplitter(),
    settings: null,
    statusPayload: null,
    mediaRecorder: null,
    mediaChunks: [],
    mediaStream: null,
    recordingCancelled: false,
    pendingBargeInMode: null,
    programmaticSubmit: false,
    dictationGen: 0,
    dictation: null,
    dockerPollTimer: null,
  };

  let setStatus = () => {};
  let updateDockButtons = () => {};

  const ttsQueue = new TtsQueue(
    (msg) => setStatus(msg),
    () => updateDockButtons()
  );

  function cancelPendingCompression() {
    state.compressGen += 1;
    if (state.compressAbortCtrl) {
      try {
        state.compressAbortCtrl.abort();
      } catch (e) {}
      state.compressAbortCtrl = null;
    }
  }

  const _origTtsClear = ttsQueue.clear.bind(ttsQueue);
  ttsQueue.clear = () => {
    cancelPendingCompression();
    _origTtsClear();
  };

  async function speakConciseReply(finalText) {
    const trimmed = String(finalText || "").trim();
    if (!trimmed || !state.speakEnabled) return;
    cancelPendingCompression();
    const gen = state.compressGen;
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state.compressAbortCtrl = ctrl;
    setStatus("Summarizing reply…");
    try {
      const res = await fetch("/wk/api/tts/compress", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl ? ctrl.signal : undefined,
        body: JSON.stringify({
          text: trimmed,
          voice: state.voiceChoice,
          fallback_language: state.fallbackLang,
          session_id: state.activeSessionId || "",
          cwd: state.activeSessionCwd || "",
        }),
      });
      if (gen !== state.compressGen || !state.speakEnabled) return;
      let spoken = trimmed;
      if (res.ok) {
        const data = await res.json().catch(() => ({}));
        if (typeof data?.text === "string" && data.text.trim()) {
          spoken = data.text.trim();
        }
        if (typeof data?.language === "string" && data.language) {
          state.fallbackLang = data.language;
        }
      }
      if (gen !== state.compressGen || !state.speakEnabled) return;
      state.lastSpokenText = spoken;
      ttsQueue.enqueue(spoken, state.fallbackLang);
    } catch (e) {
      if (gen !== state.compressGen || !state.speakEnabled) return;
      if (e && e.name === "AbortError") return;
      state.lastSpokenText = trimmed;
      ttsQueue.enqueue(trimmed, state.fallbackLang);
    } finally {
      if (state.compressAbortCtrl === ctrl) state.compressAbortCtrl = null;
      if (gen === state.compressGen && !ttsQueue.hasActiveOrQueued) {
        setStatus("Ready");
      }
    }
  }

  const vad = new ContinuousVad({
    isRecording: () => state.recording,
    isBusy: () => state.transcribing,
    usesPreRoll: () => state.recordingUsesPreRoll,
    isPlaying: () => ttsQueue.isPlaying,
    onSpeechStart: () => void startRecording({ fromContinuous: true }),
    onSpeechEnd: () => stopRecording({ cancel: false }),
    onStatus: (msg) => setStatus(msg),
  });

  function handleAgentEvent(sessionId, payload, sourceEs) {
    if (!payload || typeof payload !== "object") return;
    // Ignore late events arriving from a superseded EventSource instance.
    if (sourceEs && state.activeEventSource && sourceEs !== state.activeEventSource) return;

    if (sessionId && sessionId !== state.activeSessionId) {
      state.activeSessionId = sessionId;
      ttsQueue.clear();
      vad.onSessionChanged();
    }

    switch (payload.type) {
      case "connected":
        state.isStreaming = Boolean(payload.isStreaming);
        if (!state.isStreaming) state.suppressTtsUntilNextMessage = false;
        updateDockButtons();
        return;
      case "session_replaced":
        if (payload.newSessionId) {
          state.activeSessionId = payload.newSessionId;
          state.suppressTtsUntilNextMessage = false;
          ttsQueue.clear();
          vad.onSessionChanged();
        }
        return;
      case "agent_start":
        state.turnAssistantText = "";
        state.turnHasSpoken = false;
        return;
      case "message_start":
        if (payload.message?.role === "assistant") {
          state.isStreaming = true;
          state.suppressTtsUntilNextMessage = false;
          state.turnHasSpoken = false;
          state.currentAssistantBuffer = "";
          state.splitter.reset();
          updateDockButtons();
        }
        return;
      case "message_update": {
        const ev = payload.assistantMessageEvent;
        if (ev?.type === "text_delta" && typeof ev.delta === "string" && ev.delta) {
          state.isStreaming = true;
          state.currentAssistantBuffer += ev.delta;
          if (!state.conciseVoice && !state.suppressTtsUntilNextMessage) {
            for (const s of state.splitter.feed(ev.delta)) {
              ttsQueue.enqueue(s, state.fallbackLang);
            }
          }
        }
        return;
      }
      case "message_end": {
        const msg = payload.message;
        if (msg?.role === "assistant") {
          if (!state.conciseVoice && !state.suppressTtsUntilNextMessage) {
            for (const tail of state.splitter.flush()) ttsQueue.enqueue(tail, state.fallbackLang);
          } else {
            state.splitter.reset();
          }
          let finalMsgText = state.currentAssistantBuffer.trim();
          if (!finalMsgText && Array.isArray(msg.content)) {
            finalMsgText = msg.content
              .filter((b) => b?.type === "text" && typeof b.text === "string")
              .map((b) => b.text)
              .join(" ")
              .trim();
          }
          if (finalMsgText) {
            state.lastAssistantText = finalMsgText;
            state.turnAssistantText = finalMsgText;
          }
        }
        return;
      }
      case "agent_settled":
      case "prompt_done":
      case "agent_end": {
        state.isStreaming = false;
        const suppressed = state.suppressTtsUntilNextMessage;
        state.suppressTtsUntilNextMessage = false;
        if (payload.aborted) {
          state.splitter.reset();
          state.turnAssistantText = "";
          state.turnHasSpoken = true;
          ttsQueue.clear();
          updateDockButtons();
          return;
        }
        if (state.conciseVoice) {
          state.splitter.reset();
          const finalText = (state.turnAssistantText || state.currentAssistantBuffer).trim();
          if (!suppressed && !state.turnHasSpoken && finalText && state.speakEnabled) {
            state.turnHasSpoken = true;
            state.turnAssistantText = "";
            state.currentAssistantBuffer = "";
            void speakConciseReply(finalText);
          }
        } else if (!suppressed) {
          for (const tail of state.splitter.flush()) ttsQueue.enqueue(tail, state.fallbackLang);
        } else {
          state.splitter.reset();
        }
        updateDockButtons();
        return;
      }
      default:
        return;
    }
  }

  // Intercept Pi Web's EventSource streams for /api/agent/<id>/events.
  if (typeof window.EventSource === "function") {
    const NativeEventSource = window.EventSource;
    const AGENT_EVENTS_RE = /\/api\/agent\/([^/?#]+)\/events/;

    function PatchedEventSource(url, init) {
      const es = new NativeEventSource(url, init);
      try {
        const match = String(url || "").match(AGENT_EVENTS_RE);
        if (match) {
          const sessionId = decodeURIComponent(match[1]);
          state.activeEventSource = es;
          if (sessionId !== state.activeSessionId) {
            state.activeSessionId = sessionId;
            ttsQueue.clear();
            vad.onSessionChanged();
          }
          es.addEventListener("message", (evt) => {
            try {
              handleAgentEvent(sessionId, JSON.parse(evt.data), es);
            } catch (e) {}
          });
        }
      } catch (e) {}
      return es;
    }
    PatchedEventSource.prototype = NativeEventSource.prototype;
    PatchedEventSource.CONNECTING = NativeEventSource.CONNECTING;
    PatchedEventSource.OPEN = NativeEventSource.OPEN;
    PatchedEventSource.CLOSED = NativeEventSource.CLOSED;
    window.EventSource = PatchedEventSource;
  }

  // Intercept Pi Web's fetch calls to /api/agent/* for instant abort-silence.
  if (typeof window.fetch === "function") {
    const nativeFetch = window.fetch.bind(window);
    const AGENT_CMD_RE = /\/api\/agent\/(?:new|[^/?#]+)(?:$|\?)/;

    window.fetch = async function patchedFetch(input, init) {
      try {
        const urlStr = typeof input === "string" ? input : input?.url || "";
        const method = ((init?.method) || (typeof input !== "string" && input?.method) || "GET").toUpperCase();
        if (
          method === "POST" &&
          AGENT_CMD_RE.test(urlStr) &&
          typeof init?.body === "string" &&
          !urlStr.includes("/wk/api/")
        ) {
          const parsed = JSON.parse(init.body);
          if (parsed && typeof parsed === "object") {
            if (typeof parsed.cwd === "string" && parsed.cwd) state.activeSessionCwd = parsed.cwd;
            if (parsed.type === "abort") {
              ttsQueue.clear();
              state.suppressTtsUntilNextMessage = false;
              state.isStreaming = false;
              updateDockButtons();
            } else if (parsed.type === "prompt" || parsed.type === "steer" || parsed.type === "follow_up") {
              ttsQueue.clear();
              if (state.isStreaming || parsed.streamingBehavior || parsed.type !== "prompt") {
                state.suppressTtsUntilNextMessage = true;
              }
            }
          }
        }
      } catch (e) {}
      return nativeFetch(input, init);
    };
  }

  // =========================================================================
  // 5. Delivering Transcribed Speech & Voice Commands into Pi Web
  // =========================================================================
  const LIVE_STT_INTERVAL_MS = 650;
  const LIVE_STT_MIN_CHUNKS = 2;

  function isVisibleComposerTextarea(el) {
    if (!el || el.disabled || el.closest("#wk-host-drawer")) return false;
    const fieldset = el.closest("fieldset");
    if (fieldset && fieldset.disabled) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 40 && rect.height > 12;
  }

  function findComposerTextarea() {
    const allExact = [...document.querySelectorAll("textarea.chat-input-textarea")].filter(
      isVisibleComposerTextarea
    );
    if (allExact.length) {
      const active = allExact.find((el) => el === document.activeElement);
      if (active) return active;
      const main = allExact.find((el) => Boolean(el.closest(".chat-input-shell")));
      if (main) return main;
      return allExact[0];
    }
    const candidates = [...document.querySelectorAll("textarea")].filter((el) => {
      if (!isVisibleComposerTextarea(el)) return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 80 && rect.height > 16;
    });
    candidates.sort((a, b) => b.getBoundingClientRect().top - a.getBoundingClientRect().top);
    return candidates[0] || null;
  }

  function setReactTextareaValue(textarea, value) {
    const next = String(value ?? "");
    const prev = String(textarea.value ?? "");
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
    if (setter) setter.call(textarea, next);
    else textarea.value = next;
    // Ensure React's internal _valueTracker sees a change even if value was mutated directly.
    if (textarea._valueTracker && prev !== next) {
      try {
        textarea._valueTracker.setValue(prev);
      } catch (e) {}
    }
    // Keep caret at the end so @file / #session / /command popups do not open mid-draft.
    try {
      if (typeof textarea.setSelectionRange === "function") {
        textarea.setSelectionRange(next.length, next.length);
      }
    } catch (e) {}
    const inputEvt =
      typeof InputEvent === "function"
        ? new InputEvent("input", { bubbles: true, inputType: "insertText", data: next })
        : new Event("input", { bubbles: true });
    textarea.dispatchEvent(inputEvt);
    textarea.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function mergeComposerText(existingValue, dictatedText) {
    const existing = String(existingValue || "");
    const dictated = String(dictatedText || "").trim();
    if (!dictated) return existing;
    if (!existing.trim()) return dictated;
    return /\s$/.test(existing) ? existing + dictated : `${existing} ${dictated}`;
  }

  function resolveSessionTextarea(session) {
    if (
      session?.textarea &&
      (session.textarea.isConnected === undefined || session.textarea.isConnected) &&
      isVisibleComposerTextarea(session.textarea)
    ) {
      return session.textarea;
    }
    const found = findComposerTextarea();
    if (session && found) session.textarea = found;
    return found;
  }

  function reconcileDictationBase(session, currentValue) {
    const current = String(currentValue || "");
    if (session.appliedFull === null) {
      session.baseText = current;
      return;
    }
    if (current === session.appliedFull) return;
    const basePrefix = session.baseText.trim() ? session.baseText : "";
    const prevSuffix =
      basePrefix && session.appliedFull.startsWith(basePrefix)
        ? session.appliedFull.slice(basePrefix.length)
        : session.appliedFull;
    if (prevSuffix && current.endsWith(prevSuffix)) {
      session.baseText = current.slice(0, current.length - prevSuffix.length);
      return;
    }
    if (session.appliedFull && current.startsWith(session.appliedFull)) {
      const extra = current.slice(session.appliedFull.length);
      session.baseText = mergeComposerText(session.baseText, extra);
      return;
    }
    session.baseText = current;
  }

  function applyDictationToComposer(session, voiceText) {
    const textarea = resolveSessionTextarea(session);
    if (!textarea) return null;
    const current = String(textarea.value || "");
    reconcileDictationBase(session, current);
    const cleaned = String(voiceText || "").trim();
    const merged = mergeComposerText(session.baseText, cleaned);
    if (merged !== current) {
      setReactTextareaValue(textarea, merged);
    }
    session.streamedText = cleaned;
    session.appliedFull = merged;
    return textarea;
  }

  function revertDictationSession(session) {
    if (!session || session.appliedFull === null) return;
    const textarea = resolveSessionTextarea(session);
    if (!textarea) return;
    const current = String(textarea.value || "");
    reconcileDictationBase(session, current);
    if (session.baseText !== current) {
      setReactTextareaValue(textarea, session.baseText);
    }
    session.streamedText = "";
    session.appliedFull = null;
  }

  function stopDictationPolling(session) {
    if (!session) return;
    if (session.timer !== null) {
      window.clearInterval(session.timer);
      session.timer = null;
    }
    if (session.abortCtrl) {
      try {
        session.abortCtrl.abort();
      } catch (e) {}
      session.abortCtrl = null;
    }
    session.inFlight = false;
  }

  function beginDictationSession({ fromContinuous = false, mimeType = "" } = {}) {
    if (state.dictation) stopDictationPolling(state.dictation);
    state.dictationGen += 1;
    const textarea = findComposerTextarea();
    const session = {
      gen: state.dictationGen,
      fromContinuous: Boolean(fromContinuous),
      mimeType: mimeType || "audio/webm",
      textarea,
      baseText: textarea ? String(textarea.value || "") : "",
      appliedFull: null,
      streamedText: "",
      lastChunkCount: 0,
      inFlight: false,
      abortCtrl: null,
      timer: null,
    };
    state.dictation = session;
    session.timer = window.setInterval(() => {
      void streamPartialTranscript(session);
    }, LIVE_STT_INTERVAL_MS);
    return session;
  }

  const SEND_LABEL_RE = /send|отправ|senden|傳送|发送|إرسال|전송|送信/i;
  const STEER_LABEL_RE = /steer|вклинить|引導|引导|توجيه|끼워넣기/i;
  const FOLLOWUP_LABEL_RE = /follow[- ]?up|в\s*очередь|後續|后续|متابعة|대기열/i;
  const STOP_LABEL_RE = /\bstop\b|стоп|停止|إيقاف|중지/i;

  function findComposerButtons(textarea, { includeDisabled = false } = {}) {
    const containers = [
      textarea.closest(".chat-composer-row"),
      textarea.parentElement,
      textarea.parentElement?.parentElement,
    ].filter((el, idx, arr) => Boolean(el) && arr.indexOf(el) === idx);

    const btnSel = includeDisabled ? "button" : "button:not([disabled])";
    let buttons = [];
    for (const container of containers) {
      const found = [...container.querySelectorAll(btnSel)].filter(
        (btn) => !btn.closest("#wk-host-drawer") && !btn.closest("#wk-composer-voice")
      );
      if (found.length) {
        buttons = found;
        break;
      }
    }
    if (!buttons.length) return { sendBtn: null, steerBtn: null, followUpBtn: null };

    const labelOf = (btn) => {
      const aria =
        btn.getAttribute("data-wk-orig-aria-label") !== null
          ? btn.getAttribute("data-wk-orig-aria-label")
          : btn.getAttribute("aria-label") || "";
      const title =
        btn.getAttribute("data-wk-orig-title") !== null
          ? btn.getAttribute("data-wk-orig-title")
          : btn.getAttribute("title") || "";
      return `${aria} ${title} ${btn.textContent || ""}`.trim();
    };

    let followUpBtn =
      buttons.find((btn) => (btn.getAttribute("aria-keyshortcuts") || "").includes("Alt+Enter")) ||
      buttons.find((btn) => FOLLOWUP_LABEL_RE.test(labelOf(btn))) ||
      null;

    let steerBtn =
      buttons.find(
        (btn) => btn !== followUpBtn && Boolean(btn.querySelector(".chat-composer-run-label"))
      ) ||
      buttons.find((btn) => btn !== followUpBtn && STEER_LABEL_RE.test(labelOf(btn))) ||
      null;

    let sendBtn =
      buttons.find((btn) => {
        if (btn === steerBtn || btn === followUpBtn) return false;
        const lbl = labelOf(btn);
        return SEND_LABEL_RE.test(lbl) && !STOP_LABEL_RE.test(lbl);
      }) ||
      textarea
        .closest("form")
        ?.querySelector(includeDisabled ? 'button[type="submit"]' : 'button[type="submit"]:not([disabled])') ||
      null;

    return { sendBtn, steerBtn, followUpBtn };
  }

  function dispatchComposerEnter(textarea, { altKey = false } = {}) {
    textarea.dispatchEvent(
      new KeyboardEvent("keydown", {
        key: "Enter",
        code: "Enter",
        keyCode: 13,
        which: 13,
        altKey,
        bubbles: true,
        cancelable: true,
      })
    );
  }

  async function resolveActiveCwd() {
    if (state.activeSessionCwd) return state.activeSessionCwd;
    try {
      const { ok, data } = await apiJson("/api/sessions");
      if (ok && Array.isArray(data.sessions)) {
        const active = data.sessions.find((s) => s?.id === state.activeSessionId) || data.sessions[0];
        if (active?.cwd) {
          state.activeSessionCwd = active.cwd;
          return active.cwd;
        }
      }
    } catch (e) {}
    try {
      const { ok, data } = await apiJson("/api/default-cwd", { method: "POST" });
      if (ok && data?.cwd) {
        state.activeSessionCwd = data.cwd;
        return data.cwd;
      }
    } catch (e) {}
    return null;
  }

  async function startNewSessionInPiWeb(firstPrompt) {
    if (vad.active) saveContinuousPref(true);
    ttsQueue.clear();
    vad.onSessionChanged();
    const cwd = await resolveActiveCwd();
    const trimmed = String(firstPrompt || "").trim();

    if (cwd && trimmed) {
      try {
        const { ok, data } = await apiJson("/api/agent/new", {
          method: "POST",
          body: { cwd, type: "prompt", message: trimmed },
        });
        if (ok && data?.sessionId) {
          state.activeSessionId = data.sessionId;
          window.location.assign(`/?session=${encodeURIComponent(data.sessionId)}`);
          return true;
        }
      } catch (e) {}
    }

    if (cwd && !trimmed) {
      window.location.assign(`/?cwd=${encodeURIComponent(cwd)}`);
      return true;
    }

    for (const el of document.querySelectorAll("button, a")) {
      if (el.closest("#wk-host-drawer")) continue;
      const txt = (el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || "").trim();
      if (/new\s*(chat|session)|新建|новая/i.test(txt)) {
        el.click();
        return true;
      }
    }
    return false;
  }

  async function abortActiveReply() {
    ttsQueue.clear();
    if (state.activeSessionId) {
      try {
        await apiJson(`/api/agent/${encodeURIComponent(state.activeSessionId)}`, {
          method: "POST",
          body: { type: "abort" },
        });
      } catch (e) {}
    }
    state.isStreaming = false;
    updateDockButtons();
    setStatus("Stopped");
  }

  function clickOrEnter(textarea, btn, { altKey = false, status = "" } = {}) {
    state.programmaticSubmit = true;
    try {
      if (btn) btn.click();
      else dispatchComposerEnter(textarea, { altKey });
    } finally {
      state.programmaticSubmit = false;
    }
    if (status) setStatus(status);
    return true;
  }

  async function waitForComposerAction(textarea, { mode = "steer", timeoutMs = 260 } = {}) {
    const started = performance.now();
    // Always yield at least once so React flushes state & updates button onClick closures.
    await new Promise((r) => setTimeout(r, 25));
    while (true) {
      const buttons = findComposerButtons(textarea);
      const hasTarget =
        state.isStreaming || buttons.steerBtn || buttons.followUpBtn
          ? Boolean(mode === "followup" ? buttons.followUpBtn : buttons.steerBtn)
          : Boolean(buttons.sendBtn);
      if (hasTarget || performance.now() - started >= timeoutMs) {
        return buttons;
      }
      await new Promise((r) => setTimeout(r, 20));
    }
  }

  async function submitPromptToPiWeb(
    promptText,
    { bargeInMode = state.bargeInMode, dictationSession = null } = {}
  ) {
    const text = String(promptText || "").trim();
    if (!text) return false;

    const mode = bargeInMode === "followup" || bargeInMode === "abort" ? bargeInMode : "steer";
    let textarea = dictationSession ? resolveSessionTextarea(dictationSession) : findComposerTextarea();

    // If a composer exists in the DOM but is briefly busy (e.g. fieldset disabled), wait rather than
    // bypassing the composer and losing typed text or attachments.
    if (!textarea && document.querySelector("textarea.chat-input-textarea")) {
      for (let i = 0; i < 10 && !textarea; i++) {
        await new Promise((r) => setTimeout(r, 25));
        textarea = findComposerTextarea();
      }
    }

    if (textarea) {
      textarea.focus();
      if (dictationSession) {
        applyDictationToComposer(dictationSession, text);
      } else {
        setReactTextareaValue(textarea, mergeComposerText(textarea.value, text));
      }

      let { sendBtn, steerBtn, followUpBtn } = await waitForComposerAction(textarea, { mode });
      if (state.isStreaming || steerBtn || followUpBtn) {
        if (mode === "abort") {
          await abortActiveReply();
          for (let i = 0; i < 16; i++) {
            await new Promise((r) => setTimeout(r, 50));
            ({ sendBtn } = findComposerButtons(textarea));
            if (sendBtn && !state.isStreaming) break;
          }
          return clickOrEnter(textarea, sendBtn, { status: "Sent to Pi" });
        }

        state.suppressTtsUntilNextMessage = true;
        if (mode === "followup") {
          return clickOrEnter(textarea, followUpBtn, { altKey: true, status: "Queued follow-up" });
        }
        return clickOrEnter(textarea, steerBtn, { status: "Steered Pi" });
      }
      return clickOrEnter(textarea, sendBtn);
    }

    if (state.activeSessionId) {
      if (state.isStreaming && mode === "abort") {
        await abortActiveReply();
      }
      const streamingBehavior =
        state.isStreaming && mode !== "abort" ? (mode === "followup" ? "followUp" : "steer") : null;
      if (streamingBehavior) state.suppressTtsUntilNextMessage = true;
      const body = streamingBehavior
        ? { type: "prompt", message: text, streamingBehavior }
        : { type: "prompt", message: text };
      const { ok } = await apiJson(
        `/api/agent/${encodeURIComponent(state.activeSessionId)}`,
        { method: "POST", body }
      );
      if (ok && streamingBehavior) setStatus(mode === "followup" ? "Queued follow-up" : "Steered Pi");
      return ok;
    }
    return false;
  }

  // =========================================================================
  // 6. Microphone Recording & Local Transcription
  // =========================================================================
  function preferredRecorderMime() {
    if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
      return "";
    }
    for (const mime of ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]) {
      if (MediaRecorder.isTypeSupported(mime)) return mime;
    }
    return "";
  }

  function buildSttFormData(blob, { partial = false } = {}) {
    const form = new FormData();
    const ext = blob.type.includes("ogg") ? "ogg" : blob.type.includes("mp4") ? "m4a" : "webm";
    form.append("audio", blob, `recording.${ext}`);
    form.append("language", state.languageChoice);
    form.append("voice", state.voiceChoice);
    form.append("speak", state.speakEnabled ? "true" : "false");
    if (partial) form.append("partial", "true");
    return form;
  }

  async function streamPartialTranscript(session) {
    if (!session || session.inFlight) return;
    if (!state.recording || state.recordingCancelled || session.gen !== state.dictationGen) return;
    if (state.statusPayload?.stt?.loading) return;
    if (state.mediaChunks.length < LIVE_STT_MIN_CHUNKS) return;
    if (state.mediaChunks.length <= session.lastChunkCount) return;

    const chunks = state.mediaChunks.slice();
    session.lastChunkCount = chunks.length;
    session.inFlight = true;
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    session.abortCtrl = ctrl;

    try {
      const blob = new Blob(chunks, { type: session.mimeType || "audio/webm" });
      const res = await fetch("/wk/api/stt/transcribe", {
        method: "POST",
        body: buildSttFormData(blob, { partial: true }),
        signal: ctrl ? ctrl.signal : undefined,
      });
      if (!res.ok) return;
      const data = await res.json().catch(() => ({}));
      state.sttLoaded = true;
      if (!state.recording || state.recordingCancelled || session.gen !== state.dictationGen) return;
      const partialText = String(data.display_text || data.text || "").trim();
      if (partialText) {
        applyDictationToComposer(session, partialText);
      }
    } catch (e) {
      // Aborted or transient decode error on unfinalized partial blob — ignore cleanly.
    } finally {
      if (session.abortCtrl === ctrl) session.abortCtrl = null;
      session.inFlight = false;
    }
  }

  async function startRecording({ fromContinuous = false } = {}) {
    if (state.recording || state.startingRecording || state.transcribing) return true;
    if (!navigator.mediaDevices?.getUserMedia) {
      setStatus("Mic API unavailable (open http://127.0.0.1)");
      return false;
    }
    state.startingRecording = true;
    const startToken = ++state.recordingStartToken;
    ttsQueue.mute();
    state.recordingCancelled = false;
    state.pendingBargeInMode = null;

    let stream = null;
    let usedPreRoll = false;
    if (fromContinuous && vad.preRollStream) {
      try {
        stream = vad.preRollStream.clone();
        usedPreRoll = true;
      } catch (e) {
        stream = null;
      }
    }
    if (!stream) {
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
      } catch (err) {
        if (startToken === state.recordingStartToken) {
          state.startingRecording = false;
          ttsQueue.unmute();
          setStatus(`Mic error: ${err?.message || err}`);
        }
        return false;
      }
    }
    if (startToken !== state.recordingStartToken) {
      try {
        stream.getTracks().forEach((t) => t.stop());
      } catch (e) {}
      return false;
    }

    const mimeType = preferredRecorderMime();
    let recorder;
    try {
      recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
    } catch (err) {
      stream.getTracks().forEach((t) => t.stop());
      if (startToken === state.recordingStartToken) {
        state.startingRecording = false;
        ttsQueue.unmute();
        setStatus(`Recorder error: ${err}`);
      }
      return false;
    }

    state.mediaStream = stream;
    state.mediaRecorder = recorder;
    state.mediaChunks = [];
    state.recording = true;
    state.startingRecording = false;
    state.recordingUsesPreRoll = usedPreRoll;
    const dictationSession = beginDictationSession({
      fromContinuous,
      mimeType: mimeType || "audio/webm",
    });
    vad.onRecordingStart(fromContinuous);
    updateDockButtons();
    setStatus("Listening…");

    recorder.ondataavailable = (evt) => {
      if (evt.data && evt.data.size > 0) state.mediaChunks.push(evt.data);
    };

    recorder.onstop = async () => {
      const wasCancelled = state.recordingCancelled;
      const pendingBargeInMode = state.pendingBargeInMode;
      const chunks = state.mediaChunks.slice();
      state.mediaChunks = [];
      state.recording = false;
      state.recordingUsesPreRoll = false;
      state.mediaRecorder = null;
      state.pendingBargeInMode = null;
      stopDictationPolling(dictationSession);
      if (state.dictation === dictationSession) state.dictation = null;
      if (state.mediaStream) {
        try {
          state.mediaStream.getTracks().forEach((t) => t.stop());
        } catch (e) {}
        state.mediaStream = null;
      }

      if (wasCancelled) {
        revertDictationSession(dictationSession);
        updateDockButtons();
        setStatus("Recording cancelled");
        ttsQueue.unmute();
        return;
      }
      if (!chunks.length) {
        revertDictationSession(dictationSession);
        updateDockButtons();
        setStatus("Nothing recorded");
        ttsQueue.unmute();
        return;
      }
      state.transcribing = true;
      updateDockButtons();
      await transcribeAndSend(
        new Blob(chunks, { type: mimeType || "audio/webm" }),
        dictationSession,
        { bargeInMode: pendingBargeInMode }
      );
    };

    try {
      recorder.start(200);
    } catch (err) {
      state.recording = false;
      state.recordingUsesPreRoll = false;
      state.mediaRecorder = null;
      state.mediaChunks = [];
      stopDictationPolling(dictationSession);
      if (state.dictation === dictationSession) state.dictation = null;
      revertDictationSession(dictationSession);
      if (state.mediaStream) {
        try {
          state.mediaStream.getTracks().forEach((t) => t.stop());
        } catch (e) {}
        state.mediaStream = null;
      }
      ttsQueue.unmute();
      updateDockButtons();
      setStatus(`Recorder error: ${err?.message || err}`);
      return false;
    }
    return true;
  }

  function stopRecording({ cancel = false, bargeInMode = null } = {}) {
    if (state.startingRecording) {
      state.recordingStartToken += 1;
      state.startingRecording = false;
      state.recordingCancelled = true;
      ttsQueue.unmute();
      updateDockButtons();
      setStatus("Recording cancelled");
      return true;
    }
    if (!state.recording || !state.mediaRecorder) return false;
    state.recordingCancelled = cancel;
    state.pendingBargeInMode = cancel ? null : bargeInMode;
    if (state.dictation) stopDictationPolling(state.dictation);
    vad.onManualStop();
    try {
      if (state.mediaRecorder.state !== "inactive") state.mediaRecorder.stop();
    } catch (e) {}
    return true;
  }

  async function transcribeAndSend(blob, dictationSession = null, { bargeInMode = null } = {}) {
    state.transcribing = true;
    updateDockButtons();
    setStatus("Transcribing locally…");
    const startedAt = performance.now();
    let checkingStatus = false;
    const progressTimer = window.setInterval(async () => {
      const elapsed = Math.round((performance.now() - startedAt) / 1000);
      if (!state.sttLoaded && !checkingStatus) {
        checkingStatus = true;
        try {
          const { ok, data: st } = await apiJson("/wk/api/status", { cache: "no-store" });
          if (ok && st.stt) {
            state.sttLoaded = Boolean(st.stt.loaded);
            if (st.stt.loading) {
              setStatus(`Loading ${st.stt.model || "STT"} model… (${elapsed}s)`);
              return;
            }
          }
        } catch (e) {
        } finally {
          checkingStatus = false;
        }
      }
      setStatus(`Transcribing locally… (${elapsed}s)`);
    }, 1500);

    try {
      let data;
      try {
        const res = await fetch("/wk/api/stt/transcribe", {
          method: "POST",
          body: buildSttFormData(blob, { partial: false }),
        });
        data = await res.json().catch(() => ({}));
        if (!res.ok) {
          revertDictationSession(dictationSession);
          setStatus(data.error || "Transcription failed");
          ttsQueue.unmute();
          return;
        }
        state.sttLoaded = true;
      } catch (err) {
        revertDictationSession(dictationSession);
        setStatus(`STT error: ${err}`);
        ttsQueue.unmute();
        return;
      } finally {
        window.clearInterval(progressTimer);
      }

      if (!data.text) {
        revertDictationSession(dictationSession);
        setStatus("Didn't hear anything");
        ttsQueue.unmute();
        return;
      }

      ttsQueue.clear();
      if (state.isStreaming) state.suppressTtsUntilNextMessage = true;
      if (data.tts_lang) state.fallbackLang = data.tts_lang;

      if (data.new_session) {
        revertDictationSession(dictationSession);
        setStatus("Starting new session…");
        await startNewSessionInPiWeb(data.prompt_text || data.new_session_remainder);
        setStatus("New session started");
        return;
      }

      const ok = await submitPromptToPiWeb(data.prompt_text || data.text, {
        bargeInMode: bargeInMode || state.bargeInMode,
        dictationSession,
      });
      if (data.notes?.length) setStatus(data.notes[0]);
      else if (!ok) setStatus("Could not locate composer");
      else if (!state.isStreaming) setStatus("Sent to Pi");
    } finally {
      state.transcribing = false;
      ttsQueue.unmute();
      updateDockButtons();
    }
  }

  async function restoreContinuousIfEnabled() {
    if (!readContinuousPref() || vad.active) return false;
    const started = await vad.start();
    updateDockButtons();
    return started;
  }

  async function toggleContinuous() {
    if (vad.active) {
      saveContinuousPref(false);
      vad.stop();
    } else {
      const started = await vad.start();
      saveContinuousPref(started);
    }
    updateDockButtons();
  }

  function buildReplayCacheKey(text) {
    const trimmed = String(text || "").trim();
    const vals = state.settings?.values || {};
    const engine = vals.tts_engine || state.statusPayload?.tts?.engine || "piper";
    return JSON.stringify([
      trimmed,
      state.voiceChoice || "en",
      engine,
      vals.en_voice || "",
      vals.de_voice || "",
      vals.ru_voice || "",
      state.voiceChoice === "auto" ? state.fallbackLang || "en" : "",
    ]);
  }

  function replayMessageText(text) {
    const trimmed = String(text || "").trim();
    if (!trimmed) {
      setStatus("No message text to replay");
      return false;
    }
    return ttsQueue.replayStream(trimmed, state.fallbackLang, {
      cacheKey: buildReplayCacheKey(trimmed),
    });
  }

  function replayLastAssistantReply() {
    let text = (state.conciseVoice && state.lastSpokenText) || state.lastAssistantText;
    if (!text) {
      const nodes = document.querySelectorAll('[data-role="assistant"], [data-message-role="assistant"], .prose, article');
      for (let i = nodes.length - 1; i >= 0; i--) {
        const candidate = (nodes[i].textContent || "").trim();
        if (candidate && !nodes[i].closest("#wk-host-drawer")) {
          text = candidate;
          break;
        }
      }
    }
    if (!text) {
      setStatus("No assistant reply to replay yet");
      return;
    }
    replayMessageText(text);
  }

  // =========================================================================
  // 7. Top-Panel Host & Continuous, Bottom Speak, Message Replay & Drawer UI
  // =========================================================================
  let topHostEls = {};
  let topContEls = {};
  let bottomSpeakEls = {};
  let composerVoiceEls = {};
  const armedComposerButtons = new Set();

  function removeElAttr(el, name) {
    if (typeof el.removeAttribute === "function") el.removeAttribute(name);
    else if (el.attrs) delete el.attrs[name];
  }

  function restoreComposerButton(btn, textarea) {
    btn.classList.remove("wk-send-armed", "wk-recording", "wk-transcribing");
    removeElAttr(btn, "data-wk-send-armed");
    removeElAttr(btn, "aria-busy");
    if (btn.getAttribute("data-wk-orig-title") !== null) {
      const origTitle = btn.getAttribute("data-wk-orig-title");
      if (origTitle) btn.setAttribute("title", origTitle);
      else removeElAttr(btn, "title");
      removeElAttr(btn, "data-wk-orig-title");
    }
    if (btn.getAttribute("data-wk-orig-aria-label") !== null) {
      const origLabel = btn.getAttribute("data-wk-orig-aria-label");
      if (origLabel) btn.setAttribute("aria-label", origLabel);
      else removeElAttr(btn, "aria-label");
      removeElAttr(btn, "data-wk-orig-aria-label");
    }
    if (btn.getAttribute("data-wk-unlocked-disabled") === "1") {
      removeElAttr(btn, "data-wk-unlocked-disabled");
      if (!String(textarea?.value || "").trim()) {
        btn.disabled = true;
      }
    }
  }

  function syncComposerSendButtonState() {
    const textarea =
      (state.dictation && resolveSessionTextarea(state.dictation)) || findComposerTextarea();
    if (!state.recording && !state.transcribing) {
      for (const btn of armedComposerButtons) {
        restoreComposerButton(btn, textarea);
      }
      armedComposerButtons.clear();
      return;
    }
    if (!textarea) return;

    const { sendBtn, steerBtn, followUpBtn } = findComposerButtons(textarea, {
      includeDisabled: true,
    });
    const streamingUi = state.isStreaming || Boolean(steerBtn) || Boolean(followUpBtn);
    const primaryBtn = streamingUi
      ? state.bargeInMode === "followup"
        ? followUpBtn || steerBtn
        : steerBtn || followUpBtn
      : sendBtn;

    const targets = [];
    for (const [btn, kind] of [
      [sendBtn, "send"],
      [steerBtn, "steer"],
      [followUpBtn, "followup"],
    ]) {
      if (btn && !targets.some((t) => t.btn === btn)) targets.push({ btn, kind });
    }

    const activeSet = new Set(targets.map((t) => t.btn));
    for (const prev of [...armedComposerButtons]) {
      if (!activeSet.has(prev)) {
        restoreComposerButton(prev, textarea);
        armedComposerButtons.delete(prev);
      }
    }

    for (const { btn, kind } of targets) {
      if (btn.getAttribute("data-wk-orig-title") === null) {
        btn.setAttribute("data-wk-orig-title", btn.getAttribute("title") || "");
      }
      if (btn.getAttribute("data-wk-orig-aria-label") === null) {
        btn.setAttribute("data-wk-orig-aria-label", btn.getAttribute("aria-label") || "");
      }
      btn.setAttribute("data-wk-send-armed", "1");
      btn.classList.add("wk-send-armed");
      if (state.recording) {
        btn.classList.remove("wk-transcribing");
        removeElAttr(btn, "aria-busy");
        if (btn === primaryBtn) btn.classList.add("wk-recording");
        else btn.classList.remove("wk-recording");
        const verb = kind === "steer" ? "steer" : kind === "followup" ? "queue follow-up" : "send";
        btn.setAttribute("title", `Finish recording and ${verb} (Ctrl+Space)`);
        if (btn.disabled) {
          btn.disabled = false;
          btn.setAttribute("data-wk-unlocked-disabled", "1");
        }
      } else {
        btn.classList.remove("wk-recording");
        btn.classList.add("wk-transcribing");
        btn.setAttribute("aria-busy", "true");
        btn.setAttribute("title", "Transcribing speech before sending…");
      }
      armedComposerButtons.add(btn);
    }
  }
  let drawerEls = {};
  let composerObserver = null;
  let lastStatusText = "Ready";

  const COMPLETION_SOUND_LABELS = new Set([
    "enable completion sound",
    "disable completion sound",
    "включить звук завершения",
    "выключить звук завершения",
    "activer le son de complétion",
    "désactiver le son de complétion",
    "开启完成提示音",
    "关闭完成提示音",
    "開啟完成提示音",
    "關閉完成提示音",
    "완료 알림음 켜기",
    "완료 알림음 끄기",
    "تفعيل صوت الاكتمال",
    "تعطيل صوت الاكتمال",
  ]);

  function isCompletionSoundButton(el) {
    if (!el || el.tagName !== "BUTTON") return false;
    if (
      el.closest("#wk-host-drawer") ||
      el.closest("#wk-composer-voice")
    ) {
      return false;
    }
    const aria = String(el.getAttribute("aria-label") || "").trim().toLowerCase();
    const title = String(el.getAttribute("title") || "").trim().toLowerCase();
    return (
      COMPLETION_SOUND_LABELS.has(aria) ||
      COMPLETION_SOUND_LABELS.has(title) ||
      /completion\s+sound/i.test(aria) ||
      /completion\s+sound/i.test(title)
    );
  }

  function findCompletionSoundButton() {
    for (const btn of document.querySelectorAll("button")) {
      if (isCompletionSoundButton(btn)) return btn;
    }
    return null;
  }

  const SPEAK_ON_ICON_SVG =
    '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M2 10v3"></path>' +
    '<path d="M6 6v11"></path>' +
    '<path d="M10 3v18"></path>' +
    '<path d="M14 8v7"></path>' +
    '<path d="M18 5v13"></path>' +
    '<path d="M22 10v3"></path>' +
    "</svg>";

  const SPEAK_OFF_ICON_SVG =
    '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M2 10v3"></path>' +
    '<path d="M6 6v11"></path>' +
    '<path d="M10 3v18"></path>' +
    '<path d="M14 8v7"></path>' +
    '<path d="M18 5v13"></path>' +
    '<path d="M22 10v3"></path>' +
    '<line x1="2" y1="2" x2="22" y2="22"></line>' +
    "</svg>";

  function renderBottomSpeakButton() {
    const btn = bottomSpeakEls.btn;
    if (!btn) return;
    const enabled = Boolean(state.speakEnabled);
    btn.className = "wk-bottom-speak-btn" + (enabled ? "" : " wk-muted");
    btn.setAttribute("aria-pressed", enabled ? "true" : "false");
    const label = enabled ? "Disable spoken replies" : "Enable spoken replies";
    btn.setAttribute("aria-label", label);
    btn.title = `${label} (Alt+M)`;
    btn.textContent = "";
    btn.innerHTML = enabled ? SPEAK_ON_ICON_SVG : SPEAK_OFF_ICON_SVG;
  }

  function ensureBottomSpeakButton() {
    const btn = bottomSpeakEls.btn;
    if (!btn) return false;
    const soundBtn = findCompletionSoundButton();
    if (!soundBtn || !soundBtn.parentElement) return false;
    if (soundBtn.style?.height) {
      btn.style.height = soundBtn.style.height;
    }
    if (soundBtn.style?.width) {
      btn.style.width = soundBtn.style.width;
    }
    const parent = soundBtn.parentElement;
    if (btn.parentElement !== parent || btn.previousElementSibling !== soundBtn || !btn.isConnected) {
      parent.insertBefore(btn, soundBtn.nextSibling);
    }
    return true;
  }

  const COPY_MESSAGE_LABELS = new Set([
    "copy message",
    "копировать сообщение",
    "copier le message",
    "复制消息",
    "複製訊息",
    "메시지 복사",
    "نسخ الرسالة",
  ]);

  const replayStyleObservers = new Set();
  const observedCopyBtns = typeof WeakSet === "function" ? new WeakSet() : null;

  function isCopyMessageButton(el) {
    if (!el || el.tagName !== "BUTTON") return false;
    if (el.getAttribute("data-wk-replay") === "1") return false;
    if (
      el.closest("#wk-host-drawer") ||
      el.closest("#wk-composer-voice")
    ) {
      return false;
    }
    const title = String(el.getAttribute("title") || "").trim().toLowerCase();
    const aria = String(el.getAttribute("aria-label") || "").trim().toLowerCase();
    return (
      COPY_MESSAGE_LABELS.has(title) ||
      COPY_MESSAGE_LABELS.has(aria) ||
      /copy\s+message/i.test(title) ||
      /copy\s+message/i.test(aria)
    );
  }

  const SPEAK_SKIP_TAGS = new Set(["SCRIPT", "STYLE", "SVG", "DETAILS", "BUTTON"]);
  const SPEAK_PARA_TAGS = new Set([
    "P",
    "DIV",
    "SECTION",
    "ARTICLE",
    "H1",
    "H2",
    "H3",
    "H4",
    "H5",
    "H6",
    "BLOCKQUOTE",
    "UL",
    "OL",
  ]);
  const SPEAK_LINE_TAGS = new Set(["LI", "TR", "DT", "DD"]);
  const SPEAK_CELL_TAGS = new Set(["TD", "TH"]);

  function collectSpeakableText(node, out) {
    if (!node) return;
    if (node.nodeType === 3) {
      if (node.nodeValue) out.push(node.nodeValue);
      return;
    }
    const tag = String(node.tagName || "").toUpperCase();
    if (!tag) return;
    if (SPEAK_SKIP_TAGS.has(tag) || node.id === "wk-host-drawer") return;
    if (tag === "PRE") {
      out.push("\n\n (code omitted) \n\n");
      return;
    }
    if (tag === "BR") {
      out.push("\n");
      return;
    }
    if (tag === "HR") {
      out.push("\n\n");
      return;
    }
    const children = node.childNodes;
    if (!children || !children.length) {
      const fallback = String(node.innerText || node.textContent || "");
      if (fallback) out.push(fallback);
      return;
    }
    const isPara = SPEAK_PARA_TAGS.has(tag);
    const isLine = SPEAK_LINE_TAGS.has(tag);
    if (isPara) out.push("\n\n");
    else if (isLine) out.push("\n");
    for (let i = 0; i < children.length; i++) {
      collectSpeakableText(children[i], out);
    }
    if (isPara) out.push("\n\n");
    else if (isLine) out.push("\n");
    else if (SPEAK_CELL_TAGS.has(tag)) out.push(" ");
  }

  function extractSpeakableElementText(el) {
    if (!el) return "";
    if (el.childNodes && el.childNodes.length) {
      const parts = [];
      collectSpeakableText(el, parts);
      return parts
        .join("")
        .split(/\r?\n/)
        .map((line) => line.replace(/[ \t]+/g, " ").trim())
        .join("\n")
        .replace(/\n{3,}/g, "\n\n")
        .trim();
    }
    return String(el.innerText || el.textContent || "").trim();
  }

  function extractMessageText(copyBtn) {
    if (!copyBtn) return "";
    const actionBar = copyBtn.parentElement;
    const assistantRoot = copyBtn.closest('[data-message-role="assistant"]');
    const root = assistantRoot || actionBar?.parentElement || null;
    if (!root) return "";

    const selectors = assistantRoot
      ? [".markdown-body"]
      : [".markdown-user-message", ".markdown-custom-message", ".markdown-body"];

    for (const sel of selectors) {
      const nodes = [...root.querySelectorAll(sel)].filter(
        (el) =>
          !el.closest("#wk-host-drawer") &&
          !el.closest("details") &&
          (!actionBar || !actionBar.contains(el))
      );
      if (nodes.length) {
        const joined = nodes
          .map((el) => extractSpeakableElementText(el))
          .filter(Boolean)
          .join("\n\n");
        if (joined) return joined;
      }
    }

    const parts = [];
    for (const ch of root.children || []) {
      if (ch === actionBar || ch.tagName === "BUTTON") continue;
      const t = extractSpeakableElementText(ch);
      if (t) parts.push(t);
    }
    return parts.join("\n\n");
  }

  const REPLAY_ICON_SVG =
    '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>' +
    '<path d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>' +
    '<path d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>' +
    "</svg>";

  const REPLAY_STOP_ICON_SVG =
    '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"></rect>' +
    "</svg>";

  let activeReplayBtn = null;
  const replayBtnMeta = typeof WeakMap === "function" ? new WeakMap() : null;
  const replayBtns = new Set();

  function setReplayButtonVisual(btn, isReplaying) {
    if (!btn) return;
    btn.className = "wk-msg-replay-btn" + (isReplaying ? " wk-replaying" : "");
    btn.setAttribute("aria-pressed", isReplaying ? "true" : "false");
    const label = isReplaying ? "Stop replay" : "Replay message";
    btn.setAttribute("aria-label", label);
    btn.title = label;
    btn.innerHTML = isReplaying ? REPLAY_STOP_ICON_SVG : REPLAY_ICON_SVG;
    const copyBtn = replayBtnMeta ? replayBtnMeta.get(btn) : null;
    if (copyBtn) syncReplayVisibility(copyBtn, btn);
  }

  function syncReplayButtonsState() {
    if (activeReplayBtn && !ttsQueue.hasActiveOrQueued) {
      activeReplayBtn = null;
    }
    for (const btn of replayBtns) {
      if (btn.isConnected === false) {
        replayBtns.delete(btn);
        continue;
      }
      setReplayButtonVisual(btn, btn === activeReplayBtn);
    }
  }

  function syncReplayVisibility(copyBtn, replayBtn) {
    if (!copyBtn || !replayBtn) return;
    if (replayBtn === activeReplayBtn) {
      replayBtn.style.opacity = "1";
      replayBtn.style.pointerEvents = "auto";
      return;
    }
    const op = copyBtn.style?.opacity;
    const pe = copyBtn.style?.pointerEvents;
    if (op === "0") {
      replayBtn.style.opacity = "0";
      replayBtn.style.pointerEvents = "none";
    } else if (op !== undefined && op !== "") {
      replayBtn.style.opacity = op;
      replayBtn.style.pointerEvents = pe || "auto";
    } else {
      replayBtn.style.opacity = "";
      replayBtn.style.pointerEvents = "";
    }
  }

  function createMessageReplayButton(copyBtn) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.setAttribute("data-wk-replay", "1");
    if (replayBtnMeta) replayBtnMeta.set(btn, copyBtn);
    replayBtns.add(btn);
    setReplayButtonVisual(btn, false);
    btn.addEventListener("click", (evt) => {
      if (evt && typeof evt.preventDefault === "function") evt.preventDefault();
      if (evt && typeof evt.stopPropagation === "function") evt.stopPropagation();
      if (activeReplayBtn === btn && ttsQueue.hasActiveOrQueued) {
        activeReplayBtn = null;
        ttsQueue.clear();
        syncReplayButtonsState();
        setStatus("Ready");
        return;
      }
      const started = replayMessageText(extractMessageText(copyBtn));
      activeReplayBtn = started ? btn : null;
      syncReplayButtonsState();
    });
    if (typeof MutationObserver === "function" && (!observedCopyBtns || !observedCopyBtns.has(copyBtn))) {
      const obs = new MutationObserver(() => syncReplayVisibility(copyBtn, btn));
      try {
        obs.observe(copyBtn, { attributes: true, attributeFilter: ["style"] });
        replayStyleObservers.add(obs);
        if (observedCopyBtns) observedCopyBtns.add(copyBtn);
      } catch (e) {}
    }
    return btn;
  }

  function ensureMessageReplayButtons() {
    let added = 0;
    for (const btn of document.querySelectorAll("button")) {
      if (!isCopyMessageButton(btn)) continue;
      const parent = btn.parentElement;
      if (!parent) continue;
      if (btn.nextElementSibling?.getAttribute?.("data-wk-replay") === "1") {
        syncReplayVisibility(btn, btn.nextElementSibling);
        continue;
      }
      const replayBtn = createMessageReplayButton(btn);
      parent.insertBefore(replayBtn, btn.nextSibling);
      added += 1;
    }
    return added;
  }

  function hasUnmountedCopyMessageButton() {
    for (const btn of document.querySelectorAll("button")) {
      if (!isCopyMessageButton(btn)) continue;
      if (btn.nextElementSibling?.getAttribute?.("data-wk-replay") !== "1") return true;
    }
    return false;
  }

  function findToolsButton() {
    const exact = [...document.querySelectorAll('button[data-top-panel-button="tools"]')].filter(
      (btn) => !btn.closest("#wk-host-drawer")
    );
    if (exact.length) return exact[0];
    const mobile = [...document.querySelectorAll('button[data-mobile-toolbar-action="tools"]')].filter(
      (btn) => !btn.closest("#wk-host-drawer")
    );
    if (mobile.length) return mobile[0];
    return null;
  }

  function applyTopPanelButtonLayout(els, toolsBtn, isMobile) {
    if (!els?.btn) return;
    els.btn.classList.toggle("wk-mobile", isMobile);
    if (isMobile) {
      els.btn.style.width = toolsBtn.style?.width || "40px";
      if (els.label) els.label.style.display = "none";
      if (els.icon) {
        els.icon.setAttribute("width", "16");
        els.icon.setAttribute("height", "16");
      }
    } else {
      els.btn.style.width = "";
      if (els.label) els.label.style.display = "";
      if (els.icon) {
        els.icon.setAttribute("width", "12");
        els.icon.setAttribute("height", "12");
      }
    }
  }

  function ensureTopHostButton() {
    const hostBtn = topHostEls.btn;
    if (!hostBtn) return false;
    const toolsBtn = findToolsButton();
    if (!toolsBtn || !toolsBtn.parentElement) return false;
    const isMobile = Boolean(toolsBtn.getAttribute("data-mobile-toolbar-action"));
    applyTopPanelButtonLayout(topHostEls, toolsBtn, isMobile);
    const parent = toolsBtn.parentElement;
    if (
      hostBtn.parentElement !== parent ||
      hostBtn.previousElementSibling !== toolsBtn ||
      !hostBtn.isConnected
    ) {
      parent.insertBefore(hostBtn, toolsBtn.nextSibling);
    }
    const contBtn = topContEls.btn;
    if (contBtn) {
      applyTopPanelButtonLayout(topContEls, toolsBtn, isMobile);
      if (
        contBtn.parentElement !== parent ||
        contBtn.previousElementSibling !== hostBtn ||
        !contBtn.isConnected
      ) {
        parent.insertBefore(contBtn, hostBtn.nextSibling);
      }
    }
    return true;
  }

  function findMainComposerRow() {
    const textarea = findComposerTextarea();
    if (textarea) {
      const row = textarea.closest(".chat-composer-row");
      if (row && !row.closest("#wk-host-drawer")) return row;
    }
    const rows = [...document.querySelectorAll(".chat-composer-row")].filter(
      (el) => !el.closest("#wk-host-drawer")
    );
    return rows.find((el) => Boolean(el.closest(".chat-input-shell"))) || rows[0] || null;
  }

  function ensureComposerVoiceButtons() {
    const wrap = composerVoiceEls.wrap;
    if (!wrap) return false;
    const row = findMainComposerRow();
    if (!row) return false;
    if (wrap.parentElement !== row || !wrap.isConnected) {
      row.appendChild(wrap);
    }
    return true;
  }

  updateDockButtons = function _updateDockButtons() {
    ensureComposerVoiceButtons();
    ensureTopHostButton();
    ensureBottomSpeakButton();
    renderBottomSpeakButton();
    syncReplayButtonsState();
    syncComposerSendButtonState();
    if (composerVoiceEls.talkBtn) {
      const labelEl = composerVoiceEls.talkLabel;
      if (labelEl) labelEl.textContent = "Talk";
      else composerVoiceEls.talkBtn.textContent = "Talk";
      composerVoiceEls.talkBtn.className = "wk-composer-btn wk-primary";
      composerVoiceEls.talkBtn.setAttribute("aria-label", "Talk");
      if (state.recording) {
        composerVoiceEls.talkBtn.style.display = "none";
        composerVoiceEls.talkBtn.disabled = false;
        composerVoiceEls.talkBtn.title = "Record voice (Ctrl+Space)";
        if (composerVoiceEls.cancelBtn) composerVoiceEls.cancelBtn.style.display = "inline-flex";
      } else if (state.transcribing) {
        composerVoiceEls.talkBtn.style.display = "inline-flex";
        composerVoiceEls.talkBtn.disabled = true;
        composerVoiceEls.talkBtn.title = "Transcribing speech before sending…";
        if (composerVoiceEls.cancelBtn) composerVoiceEls.cancelBtn.style.display = "none";
      } else {
        composerVoiceEls.talkBtn.style.display = "inline-flex";
        composerVoiceEls.talkBtn.disabled = false;
        composerVoiceEls.talkBtn.title = "Record voice (Ctrl+Space)";
        if (composerVoiceEls.cancelBtn) composerVoiceEls.cancelBtn.style.display = "none";
      }
    }
    if (topContEls.btn) {
      topContEls.btn.classList.toggle("active", Boolean(vad.active));
      topContEls.btn.classList.toggle("wk-recording", Boolean(state.recording));
      topContEls.btn.setAttribute("aria-pressed", vad.active ? "true" : "false");
      if (topContEls.label) {
        topContEls.label.textContent = vad.active ? "Continuous ●" : "Continuous";
      }
      topContEls.btn.title =
        lastStatusText && lastStatusText !== "Ready"
          ? `Hands-free Continuous VAD (Alt+C) — ${lastStatusText}`
          : "Hands-free Continuous VAD (Alt+C)";
    }
  };

  function renderSettingsInDrawer(settingsPayload) {
    if (!settingsPayload || !drawerEls.langSel) return;
    state.settings = settingsPayload;
    const vals = settingsPayload.values || {};
    const opts = settingsPayload.options || {};

    state.languageChoice = vals.language || "en";
    state.voiceChoice = vals.voice || "en";
    state.speakEnabled = vals.speak !== false;
    state.conciseVoice = Boolean(vals.concise_voice);
    state.bargeInMode = vals.barge_in_mode || "steer";
    state.engineLanguages = Array.isArray(settingsPayload.engine_languages)
      ? settingsPayload.engine_languages
      : ["en", "de", "ru"];
    ttsQueue.setConfig({ enabled: state.speakEnabled, voiceChoice: state.voiceChoice });
    updateDockButtons();

    populateSelect(drawerEls.langSel, opts.language, vals.language);
    populateSelect(drawerEls.voiceSel, opts.voice, vals.voice);
    populateSelect(drawerEls.bargeInSel, opts.barge_in_mode, state.bargeInMode);
    populateSelect(drawerEls.whisperSel, opts.whisper_model, vals.whisper_model);
    populateSelect(drawerEls.ttsEngineSel, opts.tts_engine, vals.tts_engine);
    drawerEls.speakCb.checked = state.speakEnabled;
    if (drawerEls.conciseCb) drawerEls.conciseCb.checked = state.conciseVoice;

    for (const [key, sel, lbl] of [
      ["en_voice", drawerEls.enVoiceSel, drawerEls.enVoiceLbl],
      ["de_voice", drawerEls.deVoiceSel, drawerEls.deVoiceLbl],
      ["ru_voice", drawerEls.ruVoiceSel, drawerEls.ruVoiceLbl],
    ]) {
      const spec = opts[key];
      if (!spec) continue;
      if (lbl) lbl.textContent = spec.label || key;
      populateSelect(sel, spec.choices, vals[key]);
      sel.disabled = !spec.interactive;
    }

    for (const [lang, btn] of [
      ["en", drawerEls.testEnBtn],
      ["de", drawerEls.testDeBtn],
      ["ru", drawerEls.testRuBtn],
    ]) {
      if (btn) btn.disabled = !state.engineLanguages.includes(lang);
    }

    if (drawerEls.ttsWarnCard) {
      const missing = settingsPayload.missing_engine_modules || [];
      if (missing.length) {
        const extra = settingsPayload.engine_extra;
        const engineId = vals.tts_engine || "";
        const hint = extra
          ? settingsPayload.remote_speech_server
            ? `Restart <code>local-speech-server</code> with extra <code>${escapeHtml(extra)}</code> (e.g. <code>uvx --from "local-speech-server[${escapeHtml(extra)}] @ git+https://github.com/zubtsov/local-speech-server.git" local-speech-server --tts-engine ${escapeHtml(engineId)}</code>).`
            : `Install extra <code>${escapeHtml(extra)}</code> (e.g. <code>uv sync --extra ${escapeHtml(extra)}</code>) and restart.`
          : "Install the required package and restart.";
        drawerEls.ttsWarnCard.innerHTML =
          `<strong>TTS extra missing:</strong> <code>${escapeHtml(missing.join(", "))}</code>. ${hint}`;
        drawerEls.ttsWarnCard.style.display = "block";
      } else {
        drawerEls.ttsWarnCard.style.display = "none";
      }
    }

    if (drawerEls.voicesDirNote && settingsPayload.voices_dir) {
      drawerEls.voicesDirNote.innerHTML = settingsPayload.remote_speech_server
        ? `Piper voices (including <code>en_GB-jarvis-high</code>) download automatically on first use into <code>${escapeHtml(settingsPayload.voices_dir)}</code>.`
        : `Extra Piper voices: <code>local-speech-download-voices --voices-dir "${escapeHtml(settingsPayload.voices_dir)}"</code> — restart after adding voices.`;
    }
  }

  async function saveVoiceSettings(patch) {
    try {
      const { ok, data } = await apiJson("/wk/api/settings", { method: "POST", body: patch });
      if (!ok) return;
      if (data.settings) renderSettingsInDrawer(data.settings);
      if (patch.whisper_model) state.sttLoaded = false;
      if (data.notes?.length) {
        if (drawerEls.voiceToast) drawerEls.voiceToast.textContent = data.notes.join(" ");
        setStatus(data.notes[0]);
      }
    } catch (e) {}
  }

  async function testVoiceSample(lang, btn) {
    await withBusy(btn, async () => {
      if (drawerEls.voiceToast) drawerEls.voiceToast.textContent = `Synthesizing ${lang.toUpperCase()} preview…`;
      try {
        const res = await fetch("/wk/api/tts/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ language: lang }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          if (drawerEls.voiceToast) drawerEls.voiceToast.textContent = err.error || "Voice test failed.";
          return;
        }
        ttsQueue.playBlobNow(await res.blob());
        if (drawerEls.voiceToast) drawerEls.voiceToast.textContent = `Playing ${lang.toUpperCase()} voice sample.`;
      } catch (err) {
        if (drawerEls.voiceToast) drawerEls.voiceToast.textContent = `Voice test failed: ${err}`;
      }
    });
  }

  function renderBrowserCard(info) {
    if (!drawerEls.browserCard || !info) return;
    const chromeState = info.chrome_open ? "Open" : "Closed (launches on first tool call)";
    const srvState = info.server_running ? "Running" : "Stopped / external";
    drawerEls.browserCard.innerHTML =
      `<strong>Mode:</strong> <code>${escapeHtml(info.mode || "dedicated")}</code> · ` +
      `<strong>MCP:</strong> <code>${escapeHtml(info.url || "port " + (info.port || ""))}</code> (${escapeHtml(srvState)})<br>` +
      `<strong>Chrome:</strong> ${escapeHtml(chromeState)}<br>` +
      `<strong>Profile:</strong> <code>${escapeHtml(info.user_data_dir || "")}</code>`;
  }

  async function refreshHostStatus() {
    try {
      const { ok, data } = await apiJson("/wk/api/status", { cache: "no-store" });
      if (!ok) return;
      state.statusPayload = data;
      if (data.stt) state.sttLoaded = Boolean(data.stt.loaded);
      if (data.settings) renderSettingsInDrawer(data.settings);
      if (drawerEls.subTitle && data.instance) {
        drawerEls.subTitle.textContent = `${data.instance.label} · Sandbox: ${data.bridge?.sandbox || "external"}`;
      }
      if (drawerEls.sandboxCard && data.bridge) {
        const b = data.bridge;
        drawerEls.sandboxCard.innerHTML =
          `<strong>Status:</strong> <code>${escapeHtml(b.status)}</code><br>` +
          `<strong>Sandbox:</strong> <code>${escapeHtml(b.sandbox || "external")}</code><br>` +
          `<strong>Upstream:</strong> <code>${escapeHtml(b.upstream_url || "—")}</code><br>` +
          `${escapeHtml(b.message || "")}`;
      }
      if (drawerEls.sandboxLogs && data.bridge) {
        const tail = Array.isArray(data.bridge.log_tail) ? data.bridge.log_tail : [];
        drawerEls.sandboxLogs.textContent = tail.length ? tail.join("\n") : "(no logs yet)";
      }
      if (drawerEls.browserCard && data.browser) renderBrowserCard(data.browser);
      if (drawerEls.promptBox && data.system_prompt && document.activeElement !== drawerEls.promptBox) {
        drawerEls.promptBox.value = data.system_prompt.text || "";
        if (drawerEls.promptHint) {
          drawerEls.promptHint.textContent = data.system_prompt.path
            ? `Editable file: ${data.system_prompt.path} (synced to ~/.pi/agent/APPEND_SYSTEM.md)`
            : "Appended to Pi's built-in system prompt (~/.pi/agent/APPEND_SYSTEM.md)";
        }
      }
      updateDockButtons();
    } catch (e) {}
  }

  async function refreshSandboxesList() {
    if (!drawerEls.sandboxSel) return;
    try {
      const { ok, data } = await apiJson("/wk/api/host/sandboxes", { cache: "no-store" });
      if (!ok) return;
      const items = Array.isArray(data.sandboxes) ? data.sandboxes : [];
      drawerEls.sandboxSel.innerHTML = "";
      for (const item of items) {
        const opt = document.createElement("option");
        opt.value = item.name;
        opt.textContent = `${item.name} (${item.status})${item.workspace ? " — " + item.workspace : ""}`;
        if (item.active) opt.selected = true;
        drawerEls.sandboxSel.appendChild(opt);
      }
    } catch (e) {}
  }

  function stopDockerLoginPoll() {
    if (state.dockerPollTimer !== null) {
      window.clearInterval(state.dockerPollTimer);
      state.dockerPollTimer = null;
    }
  }

  function startDockerLoginPoll() {
    stopDockerLoginPoll();
    state.dockerPollTimer = window.setInterval(async () => {
      try {
        const { ok, data } = await apiJson("/wk/api/host/auth/docker", { cache: "no-store" });
        if (!ok) return;
        if (drawerEls.dockerCard) drawerEls.dockerCard.innerHTML = data.html || escapeHtml(data.message || "");
        if (drawerEls.authToast) drawerEls.authToast.textContent = data.message || "";
        if (data.status !== "pending_login") {
          stopDockerLoginPoll();
          if (data.status === "authenticated") void refreshHostStatus();
        }
      } catch (e) {}
    }, 2000);
  }

  function buildUi() {
    const topHostBtn = document.createElement("button");
    topHostBtn.type = "button";
    topHostBtn.id = "wk-top-host";
    topHostBtn.className = "wk-top-host-btn";
    topHostBtn.setAttribute("data-top-panel-button", "wk-host");
    topHostBtn.setAttribute("aria-label", "Host settings");
    topHostBtn.setAttribute("aria-pressed", "false");
    topHostBtn.title = "Voice, Docker Sandbox, Host Browser & Auth (Alt+H)";
    topHostBtn.innerHTML =
      '<svg class="wk-host-icon" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0" aria-hidden="true">' +
      '<circle cx="12" cy="12" r="3"></circle>' +
      '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"></path>' +
      "</svg>";
    const topHostIcon = topHostBtn.querySelector("svg");
    const topHostLabel = document.createElement("span");
    topHostLabel.className = "top-bar-label";
    topHostLabel.textContent = "Host";
    topHostBtn.appendChild(topHostLabel);
    topHostEls = { btn: topHostBtn, icon: topHostIcon, label: topHostLabel };

    const topContBtn = document.createElement("button");
    topContBtn.type = "button";
    topContBtn.id = "wk-top-cont";
    topContBtn.className = "wk-top-cont-btn";
    topContBtn.setAttribute("data-top-panel-button", "wk-continuous");
    topContBtn.setAttribute("aria-label", "Continuous listening");
    topContBtn.setAttribute("aria-pressed", "false");
    topContBtn.title = "Hands-free Continuous VAD (Alt+C)";
    topContBtn.innerHTML =
      '<svg class="wk-cont-icon" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0" aria-hidden="true">' +
      '<circle cx="12" cy="12" r="2"></circle>' +
      '<path d="M16.24 7.76a6 6 0 0 1 0 8.49m-8.48-.01a6 6 0 0 1 0-8.49m11.31-2.82a10 10 0 0 1 0 14.14m-14.14 0a10 10 0 0 1 0-14.14"></path>' +
      "</svg>";
    const topContIcon = topContBtn.querySelector("svg");
    const topContLabel = document.createElement("span");
    topContLabel.className = "top-bar-label";
    topContLabel.textContent = "Continuous";
    topContBtn.appendChild(topContLabel);
    topContEls = { btn: topContBtn, icon: topContIcon, label: topContLabel };
    ensureTopHostButton();

    const bottomSpeakBtn = document.createElement("button");
    bottomSpeakBtn.type = "button";
    bottomSpeakBtn.id = "wk-bottom-speak";
    bottomSpeakEls = { btn: bottomSpeakBtn };
    renderBottomSpeakButton();
    ensureBottomSpeakButton();
    ensureMessageReplayButtons();

    const composerWrap = document.createElement("span");
    composerWrap.id = "wk-composer-voice";
    composerWrap.className = "wk-composer-voice";
    const composerTalkBtn = document.createElement("button");
    composerTalkBtn.type = "button";
    composerTalkBtn.id = "wk-composer-talk";
    composerTalkBtn.className = "wk-composer-btn wk-primary";
    composerTalkBtn.title = "Record voice (Ctrl+Space)";
    composerTalkBtn.setAttribute("aria-label", "Talk");
    composerTalkBtn.innerHTML =
      '<svg class="wk-mic-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<rect x="9" y="2" width="6" height="12" rx="3"></rect>' +
      '<path d="M5 10v2a7 7 0 0 0 14 0v-2"></path>' +
      '<line x1="12" y1="19" x2="12" y2="22"></line>' +
      "</svg>";
    const composerTalkLabel = document.createElement("span");
    composerTalkLabel.className = "wk-composer-talk-label";
    composerTalkLabel.textContent = "Talk";
    composerTalkBtn.appendChild(composerTalkLabel);

    const composerCancelBtn = document.createElement("button");
    composerCancelBtn.type = "button";
    composerCancelBtn.id = "wk-composer-cancel";
    composerCancelBtn.className = "wk-composer-btn wk-composer-cancel";
    composerCancelBtn.style.display = "none";
    composerCancelBtn.title = "Cancel recording (Esc)";
    composerCancelBtn.setAttribute("aria-label", "Cancel recording");
    composerCancelBtn.textContent = "Cancel";

    composerWrap.appendChild(composerTalkBtn);
    composerWrap.appendChild(composerCancelBtn);
    composerVoiceEls = {
      wrap: composerWrap,
      talkBtn: composerTalkBtn,
      talkLabel: composerTalkLabel,
      cancelBtn: composerCancelBtn,
    };
    ensureComposerVoiceButtons();

    if (typeof MutationObserver === "function") {
      let mountScheduled = false;
      const scheduleMount = () => {
        if (mountScheduled) return;
        mountScheduled = true;
        const run = () => {
          mountScheduled = false;
          ensureComposerVoiceButtons();
          ensureTopHostButton();
          ensureBottomSpeakButton();
          ensureMessageReplayButtons();
          if (state.recording || state.transcribing) syncComposerSendButtonState();
        };
        if (typeof window.requestAnimationFrame === "function") {
          window.requestAnimationFrame(run);
        } else {
          setTimeout(run, 0);
        }
      };
      composerObserver = new MutationObserver(() => {
        const needComposer =
          !composerWrap.isConnected || !composerWrap.parentElement?.classList?.contains("chat-composer-row");
        const needTopHost =
          !topHostBtn.isConnected ||
          topHostBtn.previousElementSibling?.getAttribute?.("data-top-panel-button") !== "tools" ||
          !topContBtn.isConnected ||
          topContBtn.previousElementSibling !== topHostBtn;
        const needBottomSpeak =
          !bottomSpeakBtn.isConnected ||
          !isCompletionSoundButton(bottomSpeakBtn.previousElementSibling);
        let needSendArm = false;
        if (state.recording || state.transcribing) {
          const ta = (state.dictation && resolveSessionTextarea(state.dictation)) || findComposerTextarea();
          if (ta) {
            const { sendBtn, steerBtn, followUpBtn } = findComposerButtons(ta, { includeDisabled: true });
            needSendArm = [sendBtn, steerBtn, followUpBtn].some(
              (b) => b && b.getAttribute("data-wk-send-armed") !== "1"
            );
          }
        }
        if (needComposer || needTopHost || needBottomSpeak || needSendArm || hasUnmountedCopyMessageButton()) {
          scheduleMount();
        }
      });
      composerObserver.observe(document.body, { childList: true, subtree: true });
    }

    setStatus = (text) => {
      lastStatusText = String(text || "Ready");
      if (topContEls.btn) {
        topContEls.btn.title =
          lastStatusText !== "Ready"
            ? `Hands-free Continuous VAD (Alt+C) — ${lastStatusText}`
            : "Hands-free Continuous VAD (Alt+C)";
      }
    };

    const backdrop = document.createElement("div");
    backdrop.id = "wk-drawer-backdrop";
    document.body.appendChild(backdrop);

    const drawer = document.createElement("aside");
    drawer.id = "wk-host-drawer";
    drawer.setAttribute("aria-label", "Wilhelm Host & Voice Settings");
    drawer.innerHTML = `
      <div class="wk-drawer-head">
        <div>
          <div class="wk-drawer-title">Wilhelm Künstlich — Host &amp; Voice</div>
          <div class="wk-drawer-sub" id="wk-drawer-sub">Local Speech · Docker Sandbox · Host Chrome MCP</div>
        </div>
        <button type="button" class="wk-btn" id="wk-drawer-close">Close</button>
      </div>
      <div class="wk-drawer-tabs" role="tablist">
        <button type="button" data-tab="voice" class="active">Voice &amp; Speech</button>
        <button type="button" data-tab="sandbox">Docker Sandbox</button>
        <button type="button" data-tab="browser">Host Browser</button>
        <button type="button" data-tab="auth">Auth</button>
        <button type="button" data-tab="prompt">System Prompt</button>
      </div>
      <div class="wk-drawer-body">
        <div class="wk-tab-pane active" data-pane="voice">
          <div class="wk-card wk-warn-card" id="wk-tts-warn-card" style="display:none"></div>
          <label class="wk-check"><input type="checkbox" id="wk-set-speak" checked /> Speak replies aloud</label>
          <label class="wk-check"><input type="checkbox" id="wk-set-concise" /> Concise voice replies (~10s)</label>
          <div class="wk-hint" style="margin-top:-6px">When checked, speak only the final reply, compressed via the LLM to last under ~10 seconds.</div>
          <div class="wk-field">
            <label for="wk-set-lang">Recognition language</label>
            <select id="wk-set-lang"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-voice">Reply spoken language</label>
            <select id="wk-set-voice"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-barge-in">While Pi is running (voice barge-in)</label>
            <select id="wk-set-barge-in"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-whisper">Speech-to-text model (local)</label>
            <select id="wk-set-whisper"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-tts-engine">Speech synthesis engine (local)</label>
            <select id="wk-set-tts-engine"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-en-voice" id="wk-lbl-en-voice">English voice</label>
            <select id="wk-set-en-voice"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-de-voice" id="wk-lbl-de-voice">German voice</label>
            <select id="wk-set-de-voice"></select>
          </div>
          <div class="wk-field">
            <label for="wk-set-ru-voice" id="wk-lbl-ru-voice">Russian voice</label>
            <select id="wk-set-ru-voice"></select>
          </div>
          <div class="wk-btn-row">
            <button type="button" class="wk-btn" id="wk-test-en">Test EN voice</button>
            <button type="button" class="wk-btn" id="wk-test-de">Test DE voice</button>
            <button type="button" class="wk-btn" id="wk-test-ru">Test RU voice</button>
          </div>
          <div class="wk-toast" id="wk-voice-toast"></div>
          <div class="wk-card" id="wk-voices-dir-note" style="font-size:11.5px;color:var(--wk-muted)"></div>
          <div class="wk-card">
            <strong>Keyboard shortcuts &amp; voice commands</strong>
            <div class="wk-shortcuts" style="margin-top:8px">
              <kbd>Ctrl+Space</kbd><span>Start / stop &amp; send voice</span>
              <kbd>Esc</kbd><span>Cancel active recording</span>
              <kbd>Alt+S</kbd><span>Stop active reply &amp; speech</span>
              <kbd>Alt+C</kbd><span>Toggle Continuous VAD mode</span>
              <kbd>Alt+M</kbd><span>Toggle Speak replies aloud</span>
              <kbd>Alt+R</kbd><span>Replay last assistant reply</span>
              <kbd>Alt+H</kbd><span>Toggle this Host panel</span>
            </div>
            <div class="wk-hint" style="margin-top:8px">
              Say <em>"new session"</em>, <em>"neue Sitzung"</em>, or <em>"новая сессия"</em> to start a fresh chat.
            </div>
          </div>
        </div>

        <div class="wk-tab-pane" data-pane="sandbox">
          <div class="wk-card" id="wk-sandbox-card">Loading sandbox status…</div>
          <div class="wk-field">
            <label for="wk-sandbox-sel">Docker Sandbox</label>
            <select id="wk-sandbox-sel"></select>
          </div>
          <div class="wk-btn-row">
            <button type="button" class="wk-btn primary" id="wk-sandbox-connect">Connect / Switch</button>
            <button type="button" class="wk-btn" id="wk-sandbox-restart">Restart Pi Web</button>
            <button type="button" class="wk-btn" id="wk-sandbox-refresh">Refresh</button>
          </div>
          <pre class="wk-log-pre" id="wk-sandbox-logs"></pre>
        </div>

        <div class="wk-tab-pane" data-pane="browser">
          <div class="wk-card" id="wk-browser-card">Loading host Chrome status…</div>
          <div class="wk-btn-row">
            <button type="button" class="wk-btn" id="wk-browser-close">Close browser window</button>
            <button type="button" class="wk-btn" id="wk-browser-cookies">Clear cookies</button>
            <button type="button" class="wk-btn danger" id="wk-browser-reset">Reset profile</button>
            <button type="button" class="wk-btn" id="wk-browser-refresh">Refresh</button>
          </div>
          <div class="wk-toast" id="wk-browser-toast"></div>
        </div>

        <div class="wk-tab-pane" data-pane="auth">
          <div class="wk-card" id="wk-docker-auth-card">Click <strong>Check Docker status</strong> to inspect <code>sbx</code> authentication.</div>
          <div class="wk-btn-row">
            <button type="button" class="wk-btn" id="wk-docker-check">Check Docker status</button>
            <button type="button" class="wk-btn primary" id="wk-docker-login">Sign in to Docker (get code)</button>
            <button type="button" class="wk-btn" id="wk-docker-refresh">Refresh login status</button>
          </div>
          <div class="wk-toast" id="wk-auth-toast"></div>
        </div>

        <div class="wk-tab-pane" data-pane="prompt">
          <div class="wk-field">
            <label for="wk-prompt-box">Instance System Prompt (appended to Pi's built-in prompt)</label>
            <div class="wk-hint" id="wk-prompt-hint"></div>
            <textarea id="wk-prompt-box" placeholder="Optional instructions appended to Pi's system prompt…"></textarea>
          </div>
          <div class="wk-btn-row">
            <button type="button" class="wk-btn primary" id="wk-prompt-save">Save &amp; sync to sandbox</button>
          </div>
          <div class="wk-toast" id="wk-prompt-toast"></div>
        </div>
      </div>
    `;
    document.body.appendChild(drawer);

    drawerEls = {
      drawer,
      backdrop,
      subTitle: drawer.querySelector("#wk-drawer-sub"),
      ttsWarnCard: drawer.querySelector("#wk-tts-warn-card"),
      voicesDirNote: drawer.querySelector("#wk-voices-dir-note"),
      langSel: drawer.querySelector("#wk-set-lang"),
      voiceSel: drawer.querySelector("#wk-set-voice"),
      bargeInSel: drawer.querySelector("#wk-set-barge-in"),
      speakCb: drawer.querySelector("#wk-set-speak"),
      conciseCb: drawer.querySelector("#wk-set-concise"),
      whisperSel: drawer.querySelector("#wk-set-whisper"),
      ttsEngineSel: drawer.querySelector("#wk-set-tts-engine"),
      enVoiceSel: drawer.querySelector("#wk-set-en-voice"),
      deVoiceSel: drawer.querySelector("#wk-set-de-voice"),
      ruVoiceSel: drawer.querySelector("#wk-set-ru-voice"),
      enVoiceLbl: drawer.querySelector("#wk-lbl-en-voice"),
      deVoiceLbl: drawer.querySelector("#wk-lbl-de-voice"),
      ruVoiceLbl: drawer.querySelector("#wk-lbl-ru-voice"),
      testEnBtn: drawer.querySelector("#wk-test-en"),
      testDeBtn: drawer.querySelector("#wk-test-de"),
      testRuBtn: drawer.querySelector("#wk-test-ru"),
      voiceToast: drawer.querySelector("#wk-voice-toast"),
      sandboxCard: drawer.querySelector("#wk-sandbox-card"),
      sandboxSel: drawer.querySelector("#wk-sandbox-sel"),
      sandboxLogs: drawer.querySelector("#wk-sandbox-logs"),
      browserCard: drawer.querySelector("#wk-browser-card"),
      browserToast: drawer.querySelector("#wk-browser-toast"),
      dockerCard: drawer.querySelector("#wk-docker-auth-card"),
      authToast: drawer.querySelector("#wk-auth-toast"),
      promptBox: drawer.querySelector("#wk-prompt-box"),
      promptHint: drawer.querySelector("#wk-prompt-hint"),
      promptToast: drawer.querySelector("#wk-prompt-toast"),
    };

    const setDrawerOpen = (open) => {
      drawer.classList.toggle("open", open);
      backdrop.classList.toggle("open", open);
      if (topHostEls.btn) {
        topHostEls.btn.classList.toggle("active", open);
        topHostEls.btn.setAttribute("aria-pressed", open ? "true" : "false");
      }
      if (open) {
        void refreshHostStatus();
        void refreshSandboxesList();
      } else {
        stopDockerLoginPoll();
      }
    };

    drawer.querySelectorAll(".wk-drawer-tabs button").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.getAttribute("data-tab");
        drawer.querySelectorAll(".wk-drawer-tabs button").forEach((b) =>
          b.classList.toggle("active", b === btn)
        );
        drawer.querySelectorAll(".wk-tab-pane").forEach((p) =>
          p.classList.toggle("active", p.getAttribute("data-pane") === target)
        );
      });
    });

    // UI handlers
    const toggleSpeak = (next) => {
      state.speakEnabled = next;
      ttsQueue.setConfig({ enabled: next });
      updateDockButtons();
      void saveVoiceSettings({ speak: next });
    };

    composerVoiceEls.talkBtn.addEventListener("click", () => {
      if (!state.recording && !state.transcribing) void startRecording({ fromContinuous: false });
    });
    composerVoiceEls.cancelBtn.addEventListener("click", () => stopRecording({ cancel: true }));
    topContEls.btn.addEventListener("click", () => void toggleContinuous());
    bottomSpeakEls.btn.addEventListener("click", () => toggleSpeak(!state.speakEnabled));
    topHostEls.btn.addEventListener("click", () => setDrawerOpen(!drawer.classList.contains("open")));
    drawer.querySelector("#wk-drawer-close").addEventListener("click", () => setDrawerOpen(false));
    backdrop.addEventListener("click", () => setDrawerOpen(false));

    // Voice settings handlers
    drawerEls.speakCb.addEventListener("change", () => toggleSpeak(drawerEls.speakCb.checked));
    drawerEls.conciseCb.addEventListener("change", () => {
      state.conciseVoice = Boolean(drawerEls.conciseCb.checked);
      void saveVoiceSettings({ concise_voice: state.conciseVoice });
    });
    for (const [sel, key] of [
      [drawerEls.langSel, "language"],
      [drawerEls.voiceSel, "voice"],
      [drawerEls.bargeInSel, "barge_in_mode"],
      [drawerEls.whisperSel, "whisper_model"],
      [drawerEls.ttsEngineSel, "tts_engine"],
      [drawerEls.enVoiceSel, "en_voice"],
      [drawerEls.deVoiceSel, "de_voice"],
      [drawerEls.ruVoiceSel, "ru_voice"],
    ]) {
      sel.addEventListener("change", () => void saveVoiceSettings({ [key]: sel.value }));
    }
    drawerEls.testEnBtn.addEventListener("click", () => void testVoiceSample("en", drawerEls.testEnBtn));
    drawerEls.testDeBtn.addEventListener("click", () => void testVoiceSample("de", drawerEls.testDeBtn));
    drawerEls.testRuBtn.addEventListener("click", () => void testVoiceSample("ru", drawerEls.testRuBtn));

    // Sandbox handlers
    const connectBtn = drawer.querySelector("#wk-sandbox-connect");
    connectBtn.addEventListener("click", () =>
      void withBusy(connectBtn, async () => {
        const sandbox = drawerEls.sandboxSel.value;
        if (!sandbox) return;
        const { ok } = await apiJson("/wk/api/host/sandbox/connect", {
          method: "POST",
          body: { sandbox },
        });
        if (ok) window.location.reload();
      })
    );
    const restartBtn = drawer.querySelector("#wk-sandbox-restart");
    restartBtn.addEventListener("click", () =>
      void withBusy(restartBtn, async () => {
        const { ok } = await apiJson("/wk/api/host/sandbox/restart", { method: "POST" });
        if (ok) window.location.reload();
      })
    );
    drawer.querySelector("#wk-sandbox-refresh").addEventListener("click", () => {
      void refreshHostStatus();
      void refreshSandboxesList();
    });

    // Browser handlers
    for (const [id, action] of [
      ["#wk-browser-close", "close"],
      ["#wk-browser-cookies", "clear-cookies"],
      ["#wk-browser-reset", "reset-profile"],
    ]) {
      const btn = drawer.querySelector(id);
      btn.addEventListener("click", () =>
        void withBusy(btn, async () => {
          try {
            const { data } = await apiJson(`/wk/api/host/browser/${action}`, { method: "POST" });
            drawerEls.browserToast.textContent = data.message || data.error || "Done.";
            if (data.browser) renderBrowserCard(data.browser);
          } catch (err) {
            drawerEls.browserToast.textContent = `Request failed: ${err}`;
          }
        })
      );
    }
    const brRefreshBtn = drawer.querySelector("#wk-browser-refresh");
    brRefreshBtn.addEventListener("click", () =>
      void withBusy(brRefreshBtn, async () => {
        const { ok, data } = await apiJson("/wk/api/host/browser", { cache: "no-store" });
        if (ok) renderBrowserCard(data);
      })
    );

    // Auth handlers
    const renderDockerResp = (data) => {
      drawerEls.dockerCard.innerHTML = data.html || escapeHtml(data.message || "");
      drawerEls.authToast.textContent = data.message || "";
      if (data.status === "pending_login") startDockerLoginPoll();
      else stopDockerLoginPoll();
    };
    const checkDocker = async (btn) => {
      await withBusy(btn, async () => {
        try {
          const { data } = await apiJson("/wk/api/host/auth/docker", { cache: "no-store" });
          renderDockerResp(data);
        } catch (err) {
          drawerEls.authToast.textContent = `Docker check failed: ${err}`;
        }
      });
    };
    const dockerCheckBtn = drawer.querySelector("#wk-docker-check");
    const dockerRefreshBtn = drawer.querySelector("#wk-docker-refresh");
    const dockerLoginBtn = drawer.querySelector("#wk-docker-login");
    dockerCheckBtn.addEventListener("click", () => void checkDocker(dockerCheckBtn));
    dockerRefreshBtn.addEventListener("click", () => void checkDocker(dockerRefreshBtn));
    dockerLoginBtn.addEventListener("click", () =>
      void withBusy(dockerLoginBtn, async () => {
        try {
          const { data } = await apiJson("/wk/api/host/auth/docker/login", { method: "POST" });
          renderDockerResp(data);
        } catch (err) {
          drawerEls.authToast.textContent = `Docker login failed: ${err}`;
        }
      })
    );

    // System prompt handler
    const promptSaveBtn = drawer.querySelector("#wk-prompt-save");
    promptSaveBtn.addEventListener("click", () =>
      void withBusy(promptSaveBtn, async () => {
        try {
          const { data } = await apiJson("/wk/api/host/system-prompt", {
            method: "PUT",
            body: { text: drawerEls.promptBox.value },
          });
          drawerEls.promptToast.textContent = data.message || data.error || "Saved.";
        } catch (err) {
          drawerEls.promptToast.textContent = `Save failed: ${err}`;
        }
      })
    );

    // Intercept composer Send / Steer / Follow-up clicks & Enter/submit while recording or
    // transcribing so laggy partial text is never sent immediately before final STT completes.
    document.addEventListener(
      "click",
      (evt) => {
        if (state.programmaticSubmit) return;
        if (!state.recording && !state.transcribing) return;
        const target = evt.target;
        const btn = typeof target?.closest === "function" ? target.closest("button") : null;
        if (!btn) return;
        if (btn.closest("#wk-host-drawer") || btn.closest("#wk-composer-voice")) return;

        const textarea =
          (state.dictation && resolveSessionTextarea(state.dictation)) || findComposerTextarea();
        if (!textarea) return;
        const { sendBtn, steerBtn, followUpBtn } = findComposerButtons(textarea, {
          includeDisabled: true,
        });

        let overrideBargeIn = null;
        if (btn === sendBtn) {
          overrideBargeIn = null;
        } else if (btn === steerBtn) {
          overrideBargeIn = "steer";
        } else if (btn === followUpBtn) {
          overrideBargeIn = "followup";
        } else {
          return;
        }

        evt.preventDefault();
        evt.stopPropagation();
        if (typeof evt.stopImmediatePropagation === "function") evt.stopImmediatePropagation();

        if (state.recording) {
          stopRecording({ cancel: false, bargeInMode: overrideBargeIn });
        }
      },
      true
    );

    document.addEventListener(
      "submit",
      (evt) => {
        if (state.programmaticSubmit) return;
        if (!state.recording && !state.transcribing) return;
        const textarea =
          (state.dictation && resolveSessionTextarea(state.dictation)) || findComposerTextarea();
        if (!textarea) return;
        const form = textarea.closest("form");
        if (!form || evt.target !== form) return;
        evt.preventDefault();
        evt.stopPropagation();
        if (typeof evt.stopImmediatePropagation === "function") evt.stopImmediatePropagation();
        if (state.recording) stopRecording({ cancel: false });
      },
      true
    );

    // Global keyboard shortcuts & typed-message barge-in
    document.addEventListener(
      "keydown",
      (evt) => {
        if (state.programmaticSubmit) return;
        if (
          evt.key === "Enter" &&
          !evt.shiftKey &&
          !evt.isComposing &&
          evt.target?.tagName === "TEXTAREA" &&
          !evt.target.closest("#wk-host-drawer")
        ) {
          const composerTextarea =
            (state.dictation && resolveSessionTextarea(state.dictation)) || findComposerTextarea();
          if ((state.recording || state.transcribing) && evt.target === composerTextarea) {
            evt.preventDefault();
            evt.stopPropagation();
            if (typeof evt.stopImmediatePropagation === "function") evt.stopImmediatePropagation();
            if (state.recording) {
              stopRecording({
                cancel: false,
                bargeInMode: evt.altKey ? "followup" : null,
              });
            }
            return;
          }
          if (String(evt.target.value || "").trim()) {
            ttsQueue.clear();
          }
        }
      },
      true
    );

    window.addEventListener("keydown", (evt) => {
      if (evt.ctrlKey && !evt.altKey && !evt.metaKey && evt.code === "Space") {
        evt.preventDefault();
        if (state.recording) stopRecording({ cancel: false });
        else void startRecording({ fromContinuous: false });
        return;
      }
      if (evt.key === "Escape" && state.recording) {
        evt.preventDefault();
        stopRecording({ cancel: true });
        return;
      }
      if (evt.altKey && !evt.ctrlKey && !evt.metaKey) {
        const key = evt.key.toLowerCase();
        if (key === "c") {
          evt.preventDefault();
          void toggleContinuous();
        } else if (key === "m") {
          evt.preventDefault();
          toggleSpeak(!state.speakEnabled);
        } else if (key === "r") {
          evt.preventDefault();
          replayLastAssistantReply();
        } else if (key === "s") {
          evt.preventDefault();
          void abortActiveReply();
        } else if (key === "h") {
          evt.preventDefault();
          setDrawerOpen(!drawer.classList.contains("open"));
        }
      }
    });

    window.addEventListener("pagehide", () => {
      stopDockerLoginPoll();
      if (composerObserver) {
        try {
          composerObserver.disconnect();
        } catch (e) {}
        composerObserver = null;
      }
      for (const obs of replayStyleObservers) {
        try {
          obs.disconnect();
        } catch (e) {}
      }
      replayStyleObservers.clear();
      if (state.dictation) stopDictationPolling(state.dictation);
      vad.stop();
      ttsQueue.clear();
    });

    window.addEventListener("pageshow", (evt) => {
      if (evt?.persisted) void restoreContinuousIfEnabled();
    });

    window.__wkHostExtension = {
      startRecording,
      stopRecording,
      abortActiveReply,
      toggleContinuous,
      restoreContinuousIfEnabled,
      startNewSessionInPiWeb,
      replayLastAssistantReply,
      replayMessageText,
      buildReplayCacheKey,
      REPLAY_CACHE_MAX,
      extractMessageText,
      ensureMessageReplayButtons,
      refreshHostStatus,
      ensureComposerVoiceButtons,
      syncComposerSendButtonState,
      ensureTopHostButton,
      ensureBottomSpeakButton,
      findComposerTextarea,
      mergeComposerText,
      findComposerButtons,
      beginDictationSession,
      applyDictationToComposer,
      revertDictationSession,
      stopDictationPolling,
      streamPartialTranscript,
      submitPromptToPiWeb,
      handleAgentEvent,
      speakConciseReply,
      cancelPendingCompression,
      state,
      vad,
      ttsQueue,
      SentenceSplitter,
      ContinuousVad,
    };

    void refreshHostStatus();
    void restoreContinuousIfEnabled();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", buildUi, { once: true });
  } else {
    buildUi();
  }
})();
