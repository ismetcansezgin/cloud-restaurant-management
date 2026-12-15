export const KDS_AUDIO_MUTE_STORAGE_KEY = "crm_kds_audio_muted";

export type KdsAudioState = "locked" | "unlocked" | "unsupported";

export type KdsChimePreset = "new_order" | "urgent";

export type KdsWaveform = "sine" | "triangle" | "square" | "sawtooth";

export interface KdsToneStep {
  frequencyHz: number;
  startOffsetSec: number;
  durationSec: number;
  gain: number;
  waveform: KdsWaveform;
}

export interface KdsAudioPlayResult {
  played: boolean;
  reason: "played" | "muted" | "locked" | "unsupported" | "error";
}

export interface AudioParamLike {
  setValueAtTime(value: number, startTime: number): void;
  linearRampToValueAtTime(value: number, endTime: number): void;
  exponentialRampToValueAtTime(value: number, endTime: number): void;
}

export interface OscillatorNodeLike {
  type: KdsWaveform | string;
  frequency: AudioParamLike;
  connect(destination: unknown): unknown;
  start(when?: number): void;
  stop(when?: number): void;
}

export interface GainNodeLike {
  gain: AudioParamLike;
  connect(destination: unknown): unknown;
}

export interface AudioContextLike {
  readonly state: "suspended" | "running" | "closed" | string;
  readonly currentTime: number;
  readonly destination: unknown;
  createOscillator(): OscillatorNodeLike;
  createGain(): GainNodeLike;
  resume(): Promise<void>;
  close(): Promise<void>;
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface KdsAudioAlertOptions {
  createAudioContext?: (() => AudioContextLike) | null;
  storage?: StorageLike | null;
  storageKey?: string;
}

export const KDS_CHIME_PRESETS: Readonly<
  Record<KdsChimePreset, readonly KdsToneStep[]>
> = {
  new_order: [
    {
      frequencyHz: 659.25,
      startOffsetSec: 0,
      durationSec: 0.16,
      gain: 0.18,
      waveform: "triangle",
    },
    {
      frequencyHz: 880.0,
      startOffsetSec: 0.14,
      durationSec: 0.24,
      gain: 0.22,
      waveform: "triangle",
    },
  ],
  urgent: [
    {
      frequencyHz: 880.0,
      startOffsetSec: 0,
      durationSec: 0.12,
      gain: 0.2,
      waveform: "triangle",
    },
    {
      frequencyHz: 1108.73,
      startOffsetSec: 0.11,
      durationSec: 0.12,
      gain: 0.22,
      waveform: "triangle",
    },
    {
      frequencyHz: 1318.51,
      startOffsetSec: 0.22,
      durationSec: 0.22,
      gain: 0.24,
      waveform: "triangle",
    },
  ],
} as const;

function resolveDefaultAudioContextFactory(): (() => AudioContextLike) | null {
  if (typeof window === "undefined") {
    return null;
  }
  const win = window as unknown as {
    AudioContext?: new () => AudioContextLike;
    webkitAudioContext?: new () => AudioContextLike;
  };
  const Ctor = win.AudioContext ?? win.webkitAudioContext;
  if (typeof Ctor !== "function") {
    return null;
  }
  return () => new Ctor() as unknown as AudioContextLike;
}

function resolveDefaultStorage(): StorageLike | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

/**
 * Web Audio API synthesizer and mute/autoplay state controller for KDS kitchen chimes.
 */
export class KdsAudioAlertController {
  private readonly createAudioContext: (() => AudioContextLike) | null;
  private readonly storage: StorageLike | null;
  private readonly storageKey: string;
  private context: AudioContextLike | null = null;
  private muted: boolean;

  constructor(options: KdsAudioAlertOptions = {}) {
    this.createAudioContext =
      options.createAudioContext === undefined
        ? resolveDefaultAudioContextFactory()
        : options.createAudioContext;
    this.storage =
      options.storage === undefined ? resolveDefaultStorage() : options.storage;
    this.storageKey = options.storageKey ?? KDS_AUDIO_MUTE_STORAGE_KEY;
    this.muted = this.readInitialMuted();
  }

  isMuted(): boolean {
    return this.muted;
  }

  setMuted(nextMuted: boolean): boolean {
    this.muted = Boolean(nextMuted);
    this.persistMuted(this.muted);
    return this.muted;
  }

  toggleMute(): boolean {
    return this.setMuted(!this.muted);
  }

  getAudioState(): KdsAudioState {
    if (!this.createAudioContext) {
      return "unsupported";
    }
    if (this.context && this.context.state === "running") {
      return "unlocked";
    }
    return "locked";
  }

  async unlock(): Promise<KdsAudioState> {
    if (!this.createAudioContext) {
      return "unsupported";
    }
    const ctx = this.ensureContext();
    if (!ctx) {
      return "unsupported";
    }
    if (ctx.state === "suspended") {
      try {
        await ctx.resume();
      } catch {
        return "locked";
      }
    }
    return ctx.state === "running" ? "unlocked" : "locked";
  }

  async playChime(
    preset: KdsChimePreset = "new_order",
  ): Promise<KdsAudioPlayResult> {
    if (this.muted) {
      return { played: false, reason: "muted" };
    }
    if (!this.createAudioContext) {
      return { played: false, reason: "unsupported" };
    }

    const ctx = this.ensureContext();
    if (!ctx) {
      return { played: false, reason: "unsupported" };
    }

    if (ctx.state === "suspended") {
      try {
        await ctx.resume();
      } catch {
        return { played: false, reason: "locked" };
      }
    }

    if (ctx.state !== "running") {
      return { played: false, reason: "locked" };
    }

    try {
      const steps = KDS_CHIME_PRESETS[preset];
      const baseTime = ctx.currentTime;
      for (const step of steps) {
        const osc = ctx.createOscillator();
        const gainNode = ctx.createGain();
        const startTime = baseTime + step.startOffsetSec;
        const stopTime = startTime + step.durationSec;
        const attackTime = startTime + Math.min(0.02, step.durationSec * 0.2);

        osc.type = step.waveform;
        osc.frequency.setValueAtTime(step.frequencyHz, startTime);

        gainNode.gain.setValueAtTime(0.0001, startTime);
        gainNode.gain.linearRampToValueAtTime(
          Math.max(0.0002, step.gain),
          attackTime,
        );
        gainNode.gain.exponentialRampToValueAtTime(0.0001, stopTime);

        osc.connect(gainNode);
        gainNode.connect(ctx.destination);
        osc.start(startTime);
        osc.stop(stopTime + 0.02);
      }
      return { played: true, reason: "played" };
    } catch {
      return { played: false, reason: "error" };
    }
  }

  async dispose(): Promise<void> {
    const active = this.context;
    this.context = null;
    if (active && active.state !== "closed") {
      try {
        await active.close();
      } catch {
        // Ignore close errors during component teardown.
      }
    }
  }

  private ensureContext(): AudioContextLike | null {
    if (this.context && this.context.state !== "closed") {
      return this.context;
    }
    if (!this.createAudioContext) {
      return null;
    }
    try {
      this.context = this.createAudioContext();
      return this.context;
    } catch {
      return null;
    }
  }

  private readInitialMuted(): boolean {
    if (!this.storage) {
      return false;
    }
    try {
      return this.storage.getItem(this.storageKey) === "true";
    } catch {
      return false;
    }
  }

  private persistMuted(value: boolean): void {
    if (!this.storage) {
      return;
    }
    try {
      this.storage.setItem(this.storageKey, value ? "true" : "false");
    } catch {
      // Ignore storage quota / privacy mode failures.
    }
  }
}

/**
 * Factory helper creating a configured `KdsAudioAlertController` instance.
 */
export function createKdsAudioAlert(
  options: KdsAudioAlertOptions = {},
): KdsAudioAlertController {
  return new KdsAudioAlertController(options);
}
