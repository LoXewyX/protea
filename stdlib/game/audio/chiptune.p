// Chiptune synthesizer: small retro voices and a looping music sequencer.
//
// The engine mixes float samples (roughly -1..1) into a buffer and the caller
// converts them to signed 16-bit PCM. Everything is additive, so a music track
// and a sound effect can share the same buffer.
//
// A Voice covers the classic tricks:
//   - raw waves (square, pulse with duty, saw, triangle, sine, noise);
//   - attack / decay / sustain / release envelope;
//   - pluck (fast decay to silence) for plucks, blips and percussion;
//   - pitch bend that relaxes to the base note, for laser and impact sweeps;
//   - vibrato LFO (triangle, cheap enough per sample);
//   - unison: a detuned second oscillator for width;
//   - phaser: a first-order allpass mixed with the dry signal, swept by an LFO.
//
// Example:
//     var v: Voice = empty_voice();
//     init(&mut v, WAVE_PULSE, note_hz(12), 0.2, 0.18);
//     with_pluck(&mut v, 0.22);
//     with_bend(&mut v, -3.0, 0.06);
//     render(&mut v, &mut mix, frames, 48000.0);

use std::{arena, atomic, channel, io, math, thread, time};

pub const {
    WAVE_SQUARE: i64 = 0,
    WAVE_PULSE: i64 = 1,
    WAVE_SAW: i64 = 2,
    WAVE_TRIANGLE: i64 = 3,
    WAVE_SINE: i64 = 4,
    WAVE_NOISE: i64 = 5
};

// Note and voice configuration. Semitone 0 is A4 (A4_HZ); NOTE_REST marks a
// silent step in a score table.
pub const {
    NOTE_REST: i64 = -99,
    A4_HZ: f64 = 440.0,
    SEMITONE: f64 = 0.0594630943592953,
    DEFAULT_NOTE_HZ: f64 = 440.0,
    DEFAULT_DUTY: f64 = 0.5,
    DEFAULT_ATTACK: f64 = 0.004,
    DEFAULT_RELEASE: f64 = 0.03,
    DEFAULT_VIBRATO_RATE: f64 = 5.5,
    PEAK_LEVEL: f64 = 0.6
};

// Sequencer/score layout. A score is a flat i64 table owned by the caller:
//   [step_us, steps, sections, flags,
//    masks[sections], chords[sections], chord_thirds[sections],
//    notes[CHANNEL_COUNT * steps], lengths[CHANNEL_COUNT * steps],
//    note_fx[CHANNEL_COUNT * steps], note_waves[CHANNEL_COUNT * steps],
//    config[CHANNEL_COUNT * 3 + 3]]
// Channels are ordered CH_LEAD, CH_BASS, CH_PADS, CH_ARP, CH_DRUMS,
// CH_COUNTER. Notes are channel-major (channel * steps + step). Lead, pads,
// arp and counter notes are absolute semitones; bass notes are offsets from
// the section chord root; drum notes are DRUM_KICK / DRUM_SNARE / DRUM_HAT
// bit flags. Note length is a step count from 1 to MAX_NOTE_LEN. note_fx is
// NOTE_FX_INHERIT (0) to use the channel effect mask, or mask + 1 for a
// per-note override. note_waves is NOTE_WAVE_INHERIT (0) to use the channel
// wave, or wave + 1 for a per-note waveform override. Config holds waves[6],
// effect masks[6], enable[6] and drum waves[3] (kick, snare, hat).
// No song lives in the engine. Register one with request_score before
// requesting that track.
pub const {
    TRACK_CAPACITY: i64 = 16,
    STEPS_PER_SECTION: i64 = 16,
    SCORE_STEP_US: i64 = 0,
    SCORE_STEPS: i64 = 1,
    SCORE_SECTIONS: i64 = 2,
    SCORE_FLAGS: i64 = 3,
    SCORE_HEADER: i64 = 4,
    LAYER_LEAD: i64 = 1,
    LAYER_PADS: i64 = 2,
    LAYER_ARP: i64 = 4,
    LAYER_DRUMS: i64 = 8,
    LAYER_BASS: i64 = 16,
    LAYER_COUNTER: i64 = 32
};
// Editable channels share the score config order.
pub const {
    CH_LEAD: i64 = 0,
    CH_BASS: i64 = 1,
    CH_PADS: i64 = 2,
    CH_ARP: i64 = 3,
    CH_DRUMS: i64 = 4,
    CH_COUNTER: i64 = 5,
    CHANNEL_COUNT: i64 = 6
};
// Per-channel effect bits in the score config.
pub const {
    FX_PLUCK: i64 = 1,
    FX_BEND: i64 = 2,
    FX_VIBRATO: i64 = 4,
    FX_UNISON: i64 = 8,
    FX_PHASER: i64 = 16,
    NOTE_FX_INHERIT: i64 = 0,
    MAX_NOTE_LEN: i64 = 32,
    DRUM_KICK: i64 = 1,
    DRUM_SNARE: i64 = 2,
    DRUM_HAT: i64 = 4,
    NOTE_WAVE_INHERIT: i64 = 0,
    SCORE_CONFIG_WAVES: i64 = 0,
    SCORE_CONFIG_FX: i64 = 6,
    SCORE_CONFIG_ENABLE: i64 = 12,
    SCORE_CONFIG_DRUM_WAVES: i64 = 18,
    SCORE_CONFIG_SIZE: i64 = 21,
    STYLE_SOFT_PADS: i64 = 1,
    STYLE_BACKBEAT_KICK: i64 = 2,
    STYLE_DRIVE_KICK: i64 = 4,
    STYLE_FULL_HATS: i64 = 8,
    STYLE_SUB_DOUBLE: i64 = 16,
    DEFAULT_STEP_TIME: f64 = 0.2
};

// Audio engine defaults. The rate can be changed per engine with
// start_engine_at; the mixer chunk is a fixed-size stack buffer.
pub const {
    AUDIO_RATE: i64 = 48000,
    AUDIO_CHUNK_FRAMES: i64 = 1024,
    AUDIO_BATCH_CHUNKS: i64 = 8,
    AUDIO_BATCH_FRAMES: i64 = 8192,
    AUDIO_PREFILL_BATCHES: i64 = 2,
    AUDIO_SAMPLE_PEAK: i64 = 30000,
    DEFAULT_MUSIC_VOLUME: i64 = 65,
    DEFAULT_SFX_VOLUME: i64 = 80
};
const {
    AUDIO_FALLBACK_SLEEP_MS: i64 = 18,
    NANOS_PER_SECOND: i64 = 1000000000,
    LCG_SEED: u64 = 88172645463325252,
    NOTE_HZ_MASK: i64 = 65535,
    NOTE_MS_MASK: i64 = 1023,
    NOTE_MS_SHIFT: i64 = 16,
    NOTE_VOLUME_SHIFT: i64 = 26,
    NOTE_VOLUME_MASK: i64 = 65535
};

pub type Voice {
    pub {
        active: bool,
        wave: i64,
        duty: f64,
        frequency: f64,
        phase: f64,
        unison_phase: f64,
        detune: f64,
        level: f64,
        attack: f64,
        decay: f64,
        sustain: f64,
        release: f64,
        age: f64,
        total: f64,
        bend: f64,
        bend_time: f64,
        vib_depth: f64,
        vib_rate: f64,
        lfo_phase: f64,
        phaser: f64,
        phaser_phase: f64,
        ap_x: f64,
        ap_y: f64,
        noise: u64,
    },
}

pub fn empty_voice() -> Voice {
    ret Voice {
        active: false,
        wave: WAVE_SQUARE,
        duty: DEFAULT_DUTY,
        frequency: DEFAULT_NOTE_HZ,
        phase: 0.0,
        unison_phase: 0.0,
        detune: 0.0,
        level: 0.0,
        attack: DEFAULT_ATTACK,
        decay: 0.0,
        sustain: 1.0,
        release: DEFAULT_RELEASE,
        age: 0.0,
        total: 0.0,
        bend: 0.0,
        bend_time: 0.0,
        vib_depth: 0.0,
        vib_rate: DEFAULT_VIBRATO_RATE,
        lfo_phase: 0.0,
        phaser: 0.0,
        phaser_phase: 0.0,
        ap_x: 0.0,
        ap_y: 0.0,
        noise: 88172645463325252,
    };
}

// Reset a voice to a plain note with a short click-free envelope.
pub fn init(voice: &mut Voice, wave: i64, frequency: f64, level: f64, total: f64) {
    let blank: Voice = empty_voice();
    *voice = blank;
    voice.active = true;
    voice.wave = wave;
    voice.frequency = frequency;
    voice.level = level;
    voice.total = total;
    voice.noise = LCG_SEED + (frequency * 97.0) as u64;
}

// Fast decay to silence: plucks, blips, chiptune percussion.
pub fn with_pluck(voice: &mut Voice, decay: f64) {
    voice.attack = 0.002;
    voice.decay = decay;
    voice.sustain = 0.0;
    voice.release = 0.02;
    voice.duty = 0.25;
}

// Pitch starts `semitones` away and relaxes to the note over `seconds`.
pub fn with_bend(voice: &mut Voice, semitones: f64, seconds: f64) {
    voice.bend = semitones;
    voice.bend_time = seconds;
}

pub fn with_vibrato(voice: &mut Voice, depth: f64, rate: f64) {
    voice.vib_depth = depth;
    voice.vib_rate = rate;
}

// Two oscillators a few cents apart, the classic wide NES lead.
pub fn with_unison(voice: &mut Voice, cents: f64) {
    voice.detune = cents;
}

// Sweeping allpass mixed with the dry signal.
pub fn with_phaser(voice: &mut Voice, depth: f64) {
    voice.phaser = depth;
}

// Semitone 0 is A4 (440 Hz); negative values are lower octaves.
pub fn note_hz(semitone: i64) -> f64 {
    // 5-limit just intonation: pure thirds and fifths instead of the equal
    // tempered compromise. Octaves still double exactly.
    var ratios: f64[12] = [1.0,
        1.0666666666666667,
        1.125,
        1.2,
        1.25,
        1.3333333333333333,
        1.40625,
        1.5,
        1.6,
        1.6666666666666667,
        1.8,
        1.875];
    var {step: i64 = semitone, octave: i64 = 0};
    while step < 0 {
        step += 12;
        octave -= 1;
    }
    while step >= 12 {
        step -= 12;
        octave += 1;
    }
    var hz: f64 = A4_HZ * ratios[step];
    while octave > 0 {
        hz *= 2.0;
        octave -= 1;
    }
    while octave < 0 {
        hz *= 0.5;
        octave += 1;
    }
    hz
}

// Triangle LFO in -1..1 from a 0..1 phase.
fn lfo_value(phase: f64) -> f64 {
    let p: f64 = phase * 4.0;
    if p < 1.0 {
        ret p
    }
    if p < 2.0 {
        ret 2.0 - p
    }
    if p < 3.0 {
        ret -(p - 2.0)
    }
    p - 4.0
}

fn wave_at(wave: i64, phase: f64, duty: f64) -> f64 {
    if wave == WAVE_SINE {
        ret math::sin(6.283185307179586 * phase)
    }
    if wave == WAVE_TRIANGLE {
        if phase < 0.5 {
            ret phase * 4.0 - 1.0
        }
        ret 3.0 - phase * 4.0;
    }
    if wave == WAVE_SAW {
        ret phase * 2.0 - 1.0
    }
    if wave == WAVE_PULSE {
        if phase < duty {
            ret 1.0
        }
        ret -1.0;
    }
    if wave == WAVE_SQUARE {
        if phase < 0.5 {
            ret 1.0
        }
        ret -1.0;
    }
    0.0
}

fn envelope(voice: &Voice) -> f64 {
    if voice.total > 0.0 && voice.age >= voice.total {
        ret 0.0
    }
    if voice.age < voice.attack {
        ret voice.age / voice.attack
    }
    let decay_end: f64 = voice.attack + voice.decay;
    if voice.decay > 0.0 && voice.age < decay_end {
        let decay_t: f64 = (voice.age - voice.attack) / voice.decay;
        ret 1.0 - (1.0 - voice.sustain) * decay_t;
    }
    if voice.total <= 0.0 {
        ret voice.sustain
    }
    let release_start: f64 = voice.total - voice.release;
    if voice.release > 0.0 && voice.age > release_start {
        let release_t: f64 = (voice.age - release_start) / voice.release;
        if release_t >= 1.0 {
            ret 0.0
        }
        ret voice.sustain * (1.0 - release_t);
    }
    voice.sustain
}

fn voice_hz(voice: &Voice) -> f64 {
    var hz: f64 = voice.frequency;
    if voice.bend != 0.0 && voice.bend_time > 0.0 {
        var t: f64 = voice.age / voice.bend_time;
        if t > 1.0 {
            t = 1.0
        }
        hz *= 1.0 + voice.bend * SEMITONE * (1.0 - t);
    }
    if voice.vib_depth != 0.0 {
        hz *= 1.0 + voice.vib_depth * SEMITONE * lfo_value(voice.lfo_phase)
    }
    hz
}

// Advance one sample and return its contribution (dry mix, no level).
pub fn render_one(voice: &mut Voice, rate: f64) -> f64 {
    if !voice.active {
        ret 0.0
    }
    // Advance first: the attack ramp starts at zero, and returning early
    // without aging the voice would freeze it at sample zero.
    voice.age += 1.0 / rate;
    let env: f64 = envelope(voice);
    if env <= 0.0 {
        // The attack ramp starts at zero, so only stop once the voice has
        // actually finished: past its total, or past a decay into silence.
        if voice.age >= voice.total {
            voice.active = false
        } else if voice.sustain <= 0.0 && voice.age >= voice.attack + voice.decay {
            voice.active = false
        }
        ret 0.0;
    }
    var raw: f64 = 0.0;
    if voice.wave == WAVE_NOISE {
        var n: u64 = voice.noise;
        n ^= n << 13;
        n ^= n >> 7;
        n ^= n << 17;
        voice.noise = n;
        raw = ((n & 65535) as f64) / 32768.0 - 1.0;
    } else {
        raw = wave_at(voice.wave, voice.phase, voice.duty);
        if voice.detune > 0.001 {
            raw = raw * 0.62 + wave_at(voice.wave, voice.unison_phase, voice.duty) * 0.5
        }
    }
    var out: f64 = raw;
    if voice.phaser > 0.001 {
        let {
            a: f64 = 0.55 + 0.3 * lfo_value(voice.phaser_phase),
            filtered: f64 = -a * raw + voice.ap_x + a * voice.ap_y
        };
        voice.ap_x = raw;
        voice.ap_y = filtered;
        out = raw * (1.0 - voice.phaser) + filtered * voice.phaser;
        voice.phaser_phase += 0.17 / rate;
        if voice.phaser_phase >= 1.0 {
            voice.phaser_phase -= 1.0
        }
    }
    let hz: f64 = voice_hz(voice);
    voice.phase += hz / rate;
    if voice.phase >= 1.0 {
        voice.phase -= 1.0
    }
    if voice.detune > 0.001 {
        voice.unison_phase += hz * (1.0 + voice.detune * 0.0005776) / rate;
        if voice.unison_phase >= 1.0 {
            voice.unison_phase -= 1.0
        }
    }
    voice.lfo_phase += voice.vib_rate / rate;
    if voice.lfo_phase >= 1.0 {
        voice.lfo_phase -= 1.0
    }
    out * env * voice.level
}

// Add `frames` samples of this voice into `mix`.
pub fn render(voice: &mut Voice, mix: &mut[f64], frames: i64, rate: f64) {
    var index: i64 = 0;
    while index < frames {
        mix[index] += render_one(voice, rate);
        index += 1;
    }
}

// --- Music sequencer --------------------------------------------------------
//
// The sequencer is deliberately song-agnostic: a game registers one flat i64
// score table per track (see SCORE_HEADER) and the engine arranges the requested
// layers from each section mask. The same voice code can therefore drive any
// number of menu, combat, boss or ambient tracks without embedding a melody.

var {score_arena: *u8 = null, score_registry: *i64 = null};

@unsafe
fn ensure_score_registry() -> bool {
    if score_registry != null {
        ret true
    }
    score_arena = arena::new(TRACK_CAPACITY * 2 * 8 + 64);
    if score_arena == null {
        ret false
    }
    let table: *i64 = arena::alloc(score_arena, TRACK_CAPACITY * 2 * 8, 8) as *i64;
    if table == null {
        ret false
    }
    var index: i64 = 0;
    while index < TRACK_CAPACITY * 2 {
        table[index] = 0;
        index += 1;
    }
    score_registry = table;
    true
}

// Register a project score for track id 0..TRACK_CAPACITY-1. The table must
// stay alive for the whole process; a module-level array in the project is the
// natural owner. Registering a null table clears the slot.
pub fn request_score(track: i64, data: *i64, steps: i64) {
    if track < 0 || track >= TRACK_CAPACITY {
        ret
    }
    unsafe {
        if !ensure_score_registry() {
            ret
        }
        let at: i64 = track * 2;
        score_registry[at] = data as i64;
        score_registry[at + 1] = steps;
    }
}

@unsafe
fn custom_score(track: i64) -> *i64 {
    if track < 0 || track >= TRACK_CAPACITY {
        ret null
    }
    if score_registry == null {
        ret null
    }
    let raw: i64 = score_registry[track * 2];
    if raw == 0 {
        ret null
    }
    raw as *i64
}

pub type Music {
    pub {
        track: i64,
        step: i64,
        step_left: f64,
        step_time: f64,
        style: i64,
        // Steps left before a channel may retrigger.
        lead_hold: i64,
        bass_hold: i64,
        pads_hold: i64,
        arp_hold: i64,
        counter_hold: i64,
        bass: Voice,
        sub: Voice,
        lead: Voice,
        counter: Voice,
        pad_low: Voice,
        pad_high: Voice,
        arp: Voice,
        kick: Voice,
        snare: Voice,
        hat: Voice,
        score: *i64,
        score_sections: i64,
        steps: i64,
    },
}

pub fn empty_music() -> Music {
    ret Music {
        track: -1,
        step: 0,
        step_left: 0.0,
        step_time: DEFAULT_STEP_TIME,
        style: 0,
        lead_hold: 0,
        bass_hold: 0,
        pads_hold: 0,
        arp_hold: 0,
        counter_hold: 0,
        bass: empty_voice(),
        sub: empty_voice(),
        lead: empty_voice(),
        counter: empty_voice(),
        pad_low: empty_voice(),
        pad_high: empty_voice(),
        arp: empty_voice(),
        kick: empty_voice(),
        snare: empty_voice(),
        hat: empty_voice(),
        score: null,
        score_sections: 0,
        steps: 0,
    };
}

@unsafe
pub fn music_start(music: &mut Music, track: i64) {
    music.track = track;
    music.step = 0;
    music.step_left = 0.0;
    music.step_time = DEFAULT_STEP_TIME;
    music.style = 0;
    music.lead_hold = 0;
    music.bass_hold = 0;
    music.pads_hold = 0;
    music.arp_hold = 0;
    music.counter_hold = 0;
    music.score_sections = 0;
    music.steps = 0;
    if music.score == null {
        // No score registered for this track: stay silent rather than reading
        // an engine-side built-in melody.
        music.track = -1;
        ret;
    }
    let data: *i64 = music.score;
    music.step_time = (data[SCORE_STEP_US] as f64) / 1000000.0;
    if data[SCORE_STEPS] > 0 {
        music.steps = data[SCORE_STEPS]
    }
    if data[SCORE_SECTIONS] > 0 {
        music.score_sections = data[SCORE_SECTIONS]
    }
    music.style = data[SCORE_FLAGS];
}

fn score_note_len(value: i64) -> i64 {
    var len: i64 = value;
    if len < 1 {
        len = 1
    }
    if len > MAX_NOTE_LEN {
        len = MAX_NOTE_LEN
    }
    len
}

fn score_note_fx(raw: i64, channel_fx: i64) -> i64 {
    if raw > NOTE_FX_INHERIT {
        ret raw - 1
    }
    channel_fx
}

fn score_note_wave(raw: i64, channel_wave: i64) -> i64 {
    if raw > NOTE_WAVE_INHERIT {
        ret raw - 1
    }
    channel_wave
}

@unsafe
fn spawn_step(music: &mut Music, step: i64) {
    if music.score == null || music.steps <= 0 || music.score_sections <= 0 {
        ret
    }
    let {
        data: *i64 = music.score,
        sections: i64 = music.score_sections,
        s: i64 = step % STEPS_PER_SECTION,
        section: i64 = step / STEPS_PER_SECTION
    };
    if section >= sections {
        ret
    }
    let {
        flags: i64 = music.style,
        step_time: f64 = music.step_time,
        steps: i64 = music.steps,
        masks_at: i64 = SCORE_HEADER,
        chords_at: i64 = masks_at + sections,
        thirds_at: i64 = chords_at + sections,
        notes_at: i64 = thirds_at + sections,
        lengths_at: i64 = notes_at + steps * CHANNEL_COUNT,
        note_fx_at: i64 = lengths_at + steps * CHANNEL_COUNT,
        note_waves_at: i64 = note_fx_at + steps * CHANNEL_COUNT,
        config_at: i64 = note_waves_at + steps * CHANNEL_COUNT,
        mask: i64 = data[masks_at + section],
        chord: i64 = data[chords_at + section],
        third: i64 = data[thirds_at + section],
        wave_lead: i64 = data[config_at + SCORE_CONFIG_WAVES + CH_LEAD],
        wave_bass: i64 = data[config_at + SCORE_CONFIG_WAVES + CH_BASS],
        wave_pads: i64 = data[config_at + SCORE_CONFIG_WAVES + CH_PADS],
        wave_arp: i64 = data[config_at + SCORE_CONFIG_WAVES + CH_ARP],
        wave_counter: i64 = data[config_at + SCORE_CONFIG_WAVES + CH_COUNTER],
        wave_kick: i64 = data[config_at + SCORE_CONFIG_DRUM_WAVES + 0],
        wave_snare: i64 = data[config_at + SCORE_CONFIG_DRUM_WAVES + 1],
        wave_hat: i64 = data[config_at + SCORE_CONFIG_DRUM_WAVES + 2],
        fx_lead: i64 = data[config_at + SCORE_CONFIG_FX + CH_LEAD],
        fx_bass: i64 = data[config_at + SCORE_CONFIG_FX + CH_BASS],
        fx_pads: i64 = data[config_at + SCORE_CONFIG_FX + CH_PADS],
        fx_arp: i64 = data[config_at + SCORE_CONFIG_FX + CH_ARP],
        fx_drums: i64 = data[config_at + SCORE_CONFIG_FX + CH_DRUMS],
        fx_counter: i64 = data[config_at + SCORE_CONFIG_FX + CH_COUNTER],
        enabled_lead: i64 = data[config_at + SCORE_CONFIG_ENABLE + CH_LEAD],
        enabled_bass: i64 = data[config_at + SCORE_CONFIG_ENABLE + CH_BASS],
        enabled_pads: i64 = data[config_at + SCORE_CONFIG_ENABLE + CH_PADS],
        enabled_arp: i64 = data[config_at + SCORE_CONFIG_ENABLE + CH_ARP],
        enabled_drums: i64 = data[config_at + SCORE_CONFIG_ENABLE + CH_DRUMS],
        enabled_counter: i64 = data[config_at + SCORE_CONFIG_ENABLE + CH_COUNTER]
    };
    var {
        lead_value: i64 = NOTE_REST,
        bass_rel: i64 = NOTE_REST,
        pads_value: i64 = NOTE_REST,
        arp_value: i64 = NOTE_REST,
        counter_value: i64 = NOTE_REST,
        drum_code: i64 = 0,
        lead_len: i64 = 1,
        bass_len: i64 = 1,
        pads_len: i64 = 1,
        arp_len: i64 = 1,
        counter_len: i64 = 1,
        lead_note_fx: i64 = 0,
        bass_note_fx: i64 = 0,
        pads_note_fx: i64 = 0,
        arp_note_fx: i64 = 0,
        counter_note_fx: i64 = 0,
        drum_note_fx: i64 = 0,
        lead_note_wave: i64 = 0,
        bass_note_wave: i64 = 0,
        pads_note_wave: i64 = 0,
        arp_note_wave: i64 = 0,
        counter_note_wave: i64 = 0,
        drum_note_wave: i64 = 0
    };
    if step < steps {
        lead_value = data[notes_at + CH_LEAD * steps + step];
        bass_rel = data[notes_at + CH_BASS * steps + step];
        pads_value = data[notes_at + CH_PADS * steps + step];
        arp_value = data[notes_at + CH_ARP * steps + step];
        drum_code = data[notes_at + CH_DRUMS * steps + step];
        counter_value = data[notes_at + CH_COUNTER * steps + step];
        lead_len = data[lengths_at + CH_LEAD * steps + step];
        bass_len = data[lengths_at + CH_BASS * steps + step];
        pads_len = data[lengths_at + CH_PADS * steps + step];
        arp_len = data[lengths_at + CH_ARP * steps + step];
        counter_len = data[lengths_at + CH_COUNTER * steps + step];
        lead_note_fx = data[note_fx_at + CH_LEAD * steps + step];
        bass_note_fx = data[note_fx_at + CH_BASS * steps + step];
        pads_note_fx = data[note_fx_at + CH_PADS * steps + step];
        arp_note_fx = data[note_fx_at + CH_ARP * steps + step];
        counter_note_fx = data[note_fx_at + CH_COUNTER * steps + step];
        drum_note_fx = data[note_fx_at + CH_DRUMS * steps + step];
        lead_note_wave = data[note_waves_at + CH_LEAD * steps + step];
        bass_note_wave = data[note_waves_at + CH_BASS * steps + step];
        pads_note_wave = data[note_waves_at + CH_PADS * steps + step];
        arp_note_wave = data[note_waves_at + CH_ARP * steps + step];
        counter_note_wave = data[note_waves_at + CH_COUNTER * steps + step];
        drum_note_wave = data[note_waves_at + CH_DRUMS * steps + step];
    }
    let {
        lead_len_now: i64 = score_note_len(lead_len),
        bass_len_now: i64 = score_note_len(bass_len),
        pads_len_now: i64 = score_note_len(pads_len),
        arp_len_now: i64 = score_note_len(arp_len),
        counter_len_now: i64 = score_note_len(counter_len),
        fx_lead_now: i64 = score_note_fx(lead_note_fx, fx_lead),
        fx_bass_now: i64 = score_note_fx(bass_note_fx, fx_bass),
        fx_pads_now: i64 = score_note_fx(pads_note_fx, fx_pads),
        fx_arp_now: i64 = score_note_fx(arp_note_fx, fx_arp),
        fx_drums_now: i64 = score_note_fx(drum_note_fx, fx_drums),
        fx_counter_now: i64 = score_note_fx(counter_note_fx, fx_counter),
        lead_wave_now: i64 = score_note_wave(lead_note_wave, wave_lead),
        bass_wave_now: i64 = score_note_wave(bass_note_wave, wave_bass),
        pads_wave_now: i64 = score_note_wave(pads_note_wave, wave_pads),
        arp_wave_now: i64 = score_note_wave(arp_note_wave, wave_arp),
        counter_wave_now: i64 = score_note_wave(counter_note_wave, wave_counter),
        kick_wave_now: i64 = if drum_note_wave > NOTE_WAVE_INHERIT { drum_note_wave - 1 } else { wave_kick },
        snare_wave_now: i64 = if drum_note_wave > NOTE_WAVE_INHERIT { drum_note_wave - 1 } else { wave_snare },
        hat_wave_now: i64 = if drum_note_wave > NOTE_WAVE_INHERIT { drum_note_wave - 1 } else { wave_hat }
    };
    let {
        has_bass: bool = mask & LAYER_BASS != 0 && enabled_bass != 0,
        has_lead: bool = mask & LAYER_LEAD != 0 && enabled_lead != 0,
        has_pads: bool = mask & LAYER_PADS != 0 && enabled_pads != 0,
        has_arp: bool = mask & LAYER_ARP != 0 && enabled_arp != 0,
        has_drums: bool = mask & LAYER_DRUMS != 0 && enabled_drums != 0,
        has_counter: bool = mask & LAYER_COUNTER != 0 && enabled_counter != 0
    };

    if music.bass_hold > 0 {
        music.bass_hold -= 1
    }
    if has_bass && music.bass_hold == 0 && bass_rel > -50 {
        music.bass_hold = bass_len_now - 1;
        let bass_total: f64 = if bass_len_now <= 1 { step_time * 1.7 } else { step_time * (bass_len_now as f64) * 0.98 };
        init(&mut music.bass, bass_wave_now, note_hz(-24 + chord + bass_rel), 0.070, bass_total);
        if fx_bass_now & FX_PLUCK != 0 {
            with_pluck(&mut music.bass, step_time * 0.9);
        }
        music.bass.duty = 0.35;
        if fx_bass_now & FX_UNISON != 0 {
            with_unison(&mut music.bass, 5.0);
        }
        if fx_bass_now & FX_VIBRATO != 0 {
            with_vibrato(&mut music.bass, 0.12, 5.0);
        }
        if fx_bass_now & FX_BEND != 0 {
            with_bend(&mut music.bass, 2.0, 0.06);
        }
        if fx_bass_now & FX_PHASER != 0 {
            with_phaser(&mut music.bass, 0.30);
        }
    }

    // Sub-bass: the floor of the mix, an octave below the bass.
    let sub_double: bool = flags & STYLE_SUB_DOUBLE != 0;
    if has_bass && (s % 8 == 0 || sub_double && s % 4 == 0) {
        init(&mut music.sub, WAVE_TRIANGLE, note_hz(-36 + chord), 0.085, step_time * 7.0);
        music.sub.attack = 0.01;
        music.sub.release = step_time * 1.5;
    }

    // Lead: vibrato speed and depth vary per step so repeats breathe.
    if music.lead_hold > 0 {
        music.lead_hold -= 1
    }
    if has_lead && music.lead_hold == 0 && lead_value > -50 {
        music.lead_hold = lead_len_now - 1;
        let lead_total: f64 = if lead_len_now <= 1 { step_time * 2.2 } else { step_time * (lead_len_now as f64) * 0.98 };
        init(&mut music.lead, lead_wave_now, note_hz(lead_value), 0.040, lead_total);
        music.lead.duty = 0.25;
        if fx_lead_now & FX_UNISON != 0 {
            with_unison(&mut music.lead, 6.0);
        }
        if fx_lead_now & FX_VIBRATO != 0 {
            with_vibrato(&mut music.lead,
                0.09 + 0.025 * (s % 3) as f64,
                4.4 + 0.65 * (s % 5) as f64);
        }
        if fx_lead_now & FX_PLUCK != 0 {
            with_pluck(&mut music.lead, step_time * 0.9);
        }
        if fx_lead_now & FX_BEND != 0 {
            with_bend(&mut music.lead, 2.0, 0.08);
        }
        if fx_lead_now & FX_PHASER != 0 {
            with_phaser(&mut music.lead, 0.30);
        }
        music.lead.release = step_time * 0.9;
    }

    // Counter-line: explicit note table, a fifth below the lead by default.
    if music.counter_hold > 0 {
        music.counter_hold -= 1
    }
    if has_counter && music.counter_hold == 0 && counter_value > -50 {
        music.counter_hold = counter_len_now - 1;
        let counter_total: f64 = if counter_len_now <= 1 { step_time * 1.6 } else { step_time * (counter_len_now as f64) * 0.98 };
        init(&mut music.counter, counter_wave_now, note_hz(counter_value), 0.022, counter_total);
        music.counter.release = step_time;
        if fx_counter_now & FX_UNISON != 0 {
            with_unison(&mut music.counter, 8.0);
        }
        if fx_counter_now & FX_VIBRATO != 0 {
            with_vibrato(&mut music.counter, 0.10, 5.0);
        }
        if fx_counter_now & FX_PLUCK != 0 {
            with_pluck(&mut music.counter, step_time * 0.9);
        }
        if fx_counter_now & FX_BEND != 0 {
            with_bend(&mut music.counter, 2.0, 0.08);
        }
        if fx_counter_now & FX_PHASER != 0 {
            with_phaser(&mut music.counter, 0.25);
        }
    }

    // Chords: explicit root note plus the section chord third.
    if music.pads_hold > 0 {
        music.pads_hold -= 1
    }
    if has_pads && music.pads_hold == 0 && pads_value > -50 {
        music.pads_hold = pads_len_now - 1;
        let {
            soft: bool = flags & STYLE_SOFT_PADS != 0,
            pad_lenf: f64 = pads_len_now as f64,
            pad_total: f64 = if soft { step_time * pad_lenf * 1.08 } else { step_time * pad_lenf * 0.55 }
        };
        if soft {
            init(&mut music.pad_low, pads_wave_now, note_hz(pads_value), 0.028, pad_total);
            music.pad_low.attack = step_time * pad_lenf * 0.30;
            music.pad_low.release = step_time * pad_lenf * 0.40;
            if fx_pads_now & FX_PHASER != 0 {
                with_phaser(&mut music.pad_low, 0.30);
            }
            if fx_pads_now & FX_PLUCK != 0 {
                with_pluck(&mut music.pad_low, step_time * 0.9);
            }
            if fx_pads_now & FX_UNISON != 0 {
                with_unison(&mut music.pad_low, 9.0);
            }
            if fx_pads_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.pad_low, 0.09, 5.5);
            }
            if fx_pads_now & FX_BEND != 0 {
                with_bend(&mut music.pad_low, 2.0, 0.08);
            }
            init(&mut music.pad_high, pads_wave_now, note_hz(pads_value + third), 0.022, pad_total);
            music.pad_high.attack = step_time * pad_lenf * 0.35;
            music.pad_high.release = step_time * pad_lenf * 0.40;
            if fx_pads_now & FX_PHASER != 0 {
                with_phaser(&mut music.pad_high, 0.22);
            }
            if fx_pads_now & FX_PLUCK != 0 {
                with_pluck(&mut music.pad_high, step_time * 0.9);
            }
            if fx_pads_now & FX_UNISON != 0 {
                with_unison(&mut music.pad_high, 11.0);
            }
            if fx_pads_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.pad_high, 0.09, 5.5);
            }
            if fx_pads_now & FX_BEND != 0 {
                with_bend(&mut music.pad_high, 2.0, 0.08);
            }
        } else {
            init(&mut music.pad_low, pads_wave_now, note_hz(pads_value), 0.026, pad_total);
            if fx_pads_now & FX_PLUCK != 0 {
                with_pluck(&mut music.pad_low, step_time * 0.8);
            }
            if fx_pads_now & FX_UNISON != 0 {
                with_unison(&mut music.pad_low, 9.0);
            }
            music.pad_low.duty = 0.3;
            if fx_pads_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.pad_low, 0.09, 5.5);
            }
            if fx_pads_now & FX_PHASER != 0 {
                with_phaser(&mut music.pad_low, 0.30);
            }
            if fx_pads_now & FX_BEND != 0 {
                with_bend(&mut music.pad_low, 2.0, 0.08);
            }
            init(&mut music.pad_high, pads_wave_now, note_hz(pads_value + third), 0.020, pad_total);
            if fx_pads_now & FX_PLUCK != 0 {
                with_pluck(&mut music.pad_high, step_time * 0.75);
            }
            if fx_pads_now & FX_UNISON != 0 {
                with_unison(&mut music.pad_high, 12.0);
            }
            if fx_pads_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.pad_high, 0.09, 5.5);
            }
            if fx_pads_now & FX_PHASER != 0 {
                with_phaser(&mut music.pad_high, 0.22);
            }
            if fx_pads_now & FX_BEND != 0 {
                with_bend(&mut music.pad_high, 2.0, 0.08);
            }
        }
    }

    // Arpeggio: explicit note table, one note per step by default.
    if music.arp_hold > 0 {
        music.arp_hold -= 1
    }
    if has_arp && music.arp_hold == 0 && arp_value > -50 {
        music.arp_hold = arp_len_now - 1;
        let arp_total: f64 = if arp_len_now <= 1 { step_time * 0.9 } else { step_time * (arp_len_now as f64) * 0.95 };
        init(&mut music.arp, arp_wave_now, note_hz(arp_value), 0.018, arp_total);
        music.arp.duty = 0.125;
        music.arp.release = step_time * 0.5;
        if fx_arp_now & FX_PLUCK != 0 {
            with_pluck(&mut music.arp, step_time * 0.7);
        }
        if fx_arp_now & FX_UNISON != 0 {
            with_unison(&mut music.arp, 4.0);
        }
        if fx_arp_now & FX_VIBRATO != 0 {
            with_vibrato(&mut music.arp, 0.10, 6.0);
        }
        if fx_arp_now & FX_BEND != 0 {
            with_bend(&mut music.arp, 2.0, 0.06);
        }
        if fx_arp_now & FX_PHASER != 0 {
            with_phaser(&mut music.arp, 0.25);
        }
    }

    // Percussion: explicit per-step bit flags for kick, snare and hat.
    if has_drums && drum_code != 0 {
        if drum_code & DRUM_KICK != 0 {
            init(&mut music.kick, kick_wave_now, 110.0, 0.14, 0.10);
            if fx_drums_now & FX_PLUCK != 0 {
                with_pluck(&mut music.kick, 0.08);
            }
            if fx_drums_now & FX_BEND != 0 {
                with_bend(&mut music.kick, -20.0, 0.05);
            }
            if fx_drums_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.kick, 0.20, 18.0);
            }
            if fx_drums_now & FX_UNISON != 0 {
                with_unison(&mut music.kick, 8.0);
            }
            if fx_drums_now & FX_PHASER != 0 {
                with_phaser(&mut music.kick, 0.25);
            }
        }
        if drum_code & DRUM_SNARE != 0 {
            init(&mut music.snare, snare_wave_now, 7000.0, 0.045, 0.10);
            with_pluck(&mut music.snare, 0.07);
            if fx_drums_now & FX_BEND != 0 {
                with_bend(&mut music.snare, -8.0, 0.04);
            }
            if fx_drums_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.snare, 0.20, 20.0);
            }
            if fx_drums_now & FX_UNISON != 0 {
                with_unison(&mut music.snare, 6.0);
            }
            if fx_drums_now & FX_PHASER != 0 {
                with_phaser(&mut music.snare, 0.25);
            }
        }
        if drum_code & DRUM_HAT != 0 {
            init(&mut music.hat, hat_wave_now, 9000.0, 0.012, 0.035);
            with_pluck(&mut music.hat, 0.03);
            if fx_drums_now & FX_BEND != 0 {
                with_bend(&mut music.hat, 3.0, 0.02);
            }
            if fx_drums_now & FX_VIBRATO != 0 {
                with_vibrato(&mut music.hat, 0.20, 24.0);
            }
            if fx_drums_now & FX_UNISON != 0 {
                with_unison(&mut music.hat, 8.0);
            }
            if fx_drums_now & FX_PHASER != 0 {
                with_phaser(&mut music.hat, 0.20);
            }
        }
    }
}

// Mix the current track for `frames` samples, advancing the sequencer.
pub fn music_render(music: &mut Music, mix: &mut[f64], frames: i64, rate: f64) {
    if music.track < 0 || music.score == null || music.steps <= 0 {
        ret
    }
    var index: i64 = 0;
    while index < frames {
        if music.step_left <= 0.0 {
            // Read the tempo live so the editor's BPM control applies at once.
            unsafe {
                let live_step_us: i64 = music.score[SCORE_STEP_US];
                if live_step_us > 0 {
                    music.step_time = (live_step_us as f64) / 1000000.0
                }
            }
            spawn_step(music, music.step);
            music.step += 1;
            if music.step >= music.steps {
                music.step = 0
            }
            music.step_left += music.step_time;
        }
        mix[index] += render_one(&mut music.bass, rate);
        mix[index] += render_one(&mut music.sub, rate);
        mix[index] += render_one(&mut music.lead, rate);
        mix[index] += render_one(&mut music.counter, rate);
        mix[index] += render_one(&mut music.pad_low, rate);
        mix[index] += render_one(&mut music.pad_high, rate);
        mix[index] += render_one(&mut music.arp, rate);
        mix[index] += render_one(&mut music.kick, rate);
        mix[index] += render_one(&mut music.snare, rate);
        mix[index] += render_one(&mut music.hat, rate);
        music.step_left -= 1.0 / rate;
        index += 1;
    }
}

// --- Audio engine -----------------------------------------------------------
//
// One background thread owns the PCM device: it mixes the requested music
// track with a one-shot effect and writes fixed chunks. The public bridge is
// deliberately small: queue a packed note, request a track, stop.

var {
    engine_channel: *u8 = null,
    engine_fd: i64 = -1,
    engine_rate: i64 = 48000,
    engine_chunk_ns: i64 = 0,
    engine_stop: i64 = 0,
    engine_request: i64 = -1,
    engine_start_step: i64 = 0,
    engine_request_seq: i64 = 0,
    engine_started_seq: i64 = -1,
    engine_anchor_ns: i64 = 0
};
// Percentages applied by the mixer: music sits under the effects by default.
var {music_volume: i64 = DEFAULT_MUSIC_VOLUME, sfx_volume: i64 = DEFAULT_SFX_VOLUME};

pub fn set_music_volume(percent: i64) {
    var value: i64 = percent;
    if value < 0 {
        value = 0
    }
    if value > 100 {
        value = 100
    }
    atomic::store(&raw music_volume, value);
}

pub fn set_sfx_volume(percent: i64) {
    var value: i64 = percent;
    if value < 0 {
        value = 0
    }
    if value > 100 {
        value = 100
    }
    atomic::store(&raw sfx_volume, value);
}

pub fn queue_note(note: i64) -> bool {
    if engine_channel == null {
        ret false
    }
    channel::spsc_try_send(engine_channel, note)
}

// Pack a one-shot effect as frequency (Hz), duration (ms) and volume.
pub fn pack_note(frequency: f64, milliseconds: i64, volume: i64) -> i64 {
    var hz: i64 = frequency as i64;
    if hz < 0 {
        hz = 0
    }
    if hz > NOTE_HZ_MASK {
        hz = NOTE_HZ_MASK
    }
    var ms: i64 = milliseconds;
    if ms < 0 {
        ms = 0
    }
    if ms > NOTE_MS_MASK {
        ms = NOTE_MS_MASK
    }
    hz | ms << NOTE_MS_SHIFT | (volume & NOTE_VOLUME_MASK) << NOTE_VOLUME_SHIFT
}

pub fn queue_sfx(frequency: f64, milliseconds: i64, volume: i64) -> bool {
    queue_note(pack_note(frequency, milliseconds, volume))
}

pub fn request_track(track: i64) {
    atomic::store(&raw engine_request, track)
}

// Restart the requested track from a step, keeping the current track id so
// the worker knows this is a fresh playback request rather than a poll.
pub fn request_sequence() -> i64 {
    atomic::load(&raw engine_request_seq)
}

// Sequence of the request the worker has actually started, and the wall clock
// time (ns) when its first chunk began to play. The editor uses both to align
// its playhead with the sound instead of guessing from the frame clock.
pub fn started_sequence() -> i64 {
    atomic::load(&raw engine_started_seq)
}

pub fn anchor_ns() -> i64 {
    atomic::load(&raw engine_anchor_ns)
}

pub fn request_track_from(track: i64, step: i64) {
    var start: i64 = step;
    if start < 0 {
        start = 0
    }
    atomic::{
        store(&raw engine_start_step, start),
        store(&raw engine_request, track),
    }
    let next: i64 = atomic::load(&raw engine_request_seq) + 1;
    atomic::store(&raw engine_request_seq, next);
}

pub fn start_engine_at(fd: i64, channel_handle: *u8, rate: i64) {
    engine_fd = fd;
    engine_channel = channel_handle;
    engine_rate = rate;
    if engine_rate <= 0 {
        engine_rate = AUDIO_RATE
    }
    engine_chunk_ns = AUDIO_CHUNK_FRAMES * NANOS_PER_SECOND / engine_rate;
    atomic::{
        store(&raw engine_stop, 0),
        store(&raw engine_request, -1),
        store(&raw engine_start_step, 0),
        store(&raw engine_request_seq, 0),
    }
}

pub fn start_engine(fd: i64, channel_handle: *u8) {
    start_engine_at(fd, channel_handle, AUDIO_RATE);
}

pub fn stop_engine() {
    atomic::store(&raw engine_stop, 1)
}

// Start the mixer thread; the caller keeps the handle to join it on stop.
pub fn spawn_engine() -> *u8 {
    thread::spawn_ptr(engine_worker, null)
}

// Character per sound: short notes are lasers (fast pitch drop), mid notes a
// vibratoed square, long ones a wide phaser pad.
fn voice_from_note(note: i64) -> Voice {
    var voice: Voice = empty_voice();
    let {
        frequency: f64 = (note & NOTE_HZ_MASK) as f64,
        milliseconds: i64 = note >> NOTE_MS_SHIFT & NOTE_MS_MASK,
        volume: i64 = note >> NOTE_VOLUME_SHIFT & NOTE_VOLUME_MASK
    };
    var seconds: f64 = (milliseconds as f64) / 1000.0;
    if seconds < 0.02 {
        seconds = 0.02
    }
    var level: f64 = (volume as f64) / 32767.0;
    if level > PEAK_LEVEL {
        level = PEAK_LEVEL
    }
    if milliseconds <= 45 {
        init(&mut voice, WAVE_PULSE, frequency, level, seconds);
        voice.duty = 0.125;
        with_pluck(&mut voice, seconds * 0.9);
        with_bend(&mut voice, -2.0, 0.05);
        with_unison(&mut voice, 4.0);
    } else if milliseconds <= 110 {
        init(&mut voice, WAVE_SQUARE, frequency, level, seconds);
        with_vibrato(&mut voice, 0.18, 22.0);
        with_bend(&mut voice, -1.0, 0.06);
        voice.decay = seconds * 0.4;
        voice.sustain = 0.55;
    } else if milliseconds <= 260 {
        init(&mut voice, WAVE_PULSE, frequency, level, seconds);
        voice.duty = 0.25;
        with_pluck(&mut voice, seconds * 0.7);
        with_bend(&mut voice, 2.0, 0.12);
        with_unison(&mut voice, 7.0);
        with_phaser(&mut voice, 0.25);
    } else {
        init(&mut voice, WAVE_SAW, frequency, level, seconds);
        voice.attack = 0.02;
        voice.decay = 0.12;
        voice.sustain = 0.65;
        voice.release = 0.12;
        with_unison(&mut voice, 9.0);
        with_phaser(&mut voice, 0.4);
        with_vibrato(&mut voice, 0.08, 4.5);
    }
    voice
}

@thread_entry
@unsafe
pub fn engine_worker(argument: *u8) {
    var {
        samples: i16[16384] = [0; 16384],
        mix: f64[1024] = [0.0; 1024],
        sfx: Voice = empty_voice(),
        sfx_active: bool = false,
        song: Music = empty_music(),
        current_track: i64 = -1,
        current_seq: i64 = 0,
        batch_frames: i64 = 0,
        prefill_chunks: i64 = AUDIO_PREFILL_BATCHES * AUDIO_BATCH_CHUNKS,
        anchor_pending: bool = false,
        next_ns: i64 = 0
    };
    while true {
        let {
            requested: i64 = atomic::load(&raw engine_request),
            requested_seq: i64 = atomic::load(&raw engine_request_seq)
        };
        if requested_seq != current_seq {
            current_seq = requested_seq;
            current_track = requested;
            if requested >= 0 {
                song.score = custom_score(requested);
                music_start(&mut song, requested);
                if song.steps > 0 {
                    var from_step: i64 = atomic::load(&raw engine_start_step) % song.steps;
                    if from_step < 0 {
                        from_step = 0
                    }
                    song.step = from_step;
                    song.step_left = 0.0;
                }
                // Drop buffered audio from the previous position before the
                // new step starts, so a preview begins exactly where asked.
                if engine_fd >= 0 {
                    io::audio_flush(engine_fd);
                }
                batch_frames = 0;
                next_ns = 0;
                prefill_chunks = AUDIO_PREFILL_BATCHES * AUDIO_BATCH_CHUNKS;
                anchor_pending = true;
            } else {
                atomic::{
                    store(&raw engine_started_seq, current_seq),
                    store(&raw engine_anchor_ns, 0),
                }
            }
        } else if requested != current_track {
            current_track = requested;
            if requested >= 0 {
                song.score = custom_score(requested);
                music_start(&mut song, requested);
            }
        }
        if !sfx_active {
            let note, ready = channel::spsc_try_recv(engine_channel);
            if ready {
                sfx = voice_from_note(note);
                let note_gain: f64 = (atomic::load(&raw sfx_volume) as f64) / 100.0;
                sfx.level *= note_gain;
                sfx_active = true;
            }
        }
        let stopping: bool = atomic::load(&raw engine_stop) != 0;
        if stopping && !sfx_active {
            ret
        }
        var index: i64 = 0;
        while index < AUDIO_CHUNK_FRAMES {
            mix[index] = 0.0;
            index += 1;
        }
        if current_track >= 0 {
            music_render(&mut song, &mut mix, AUDIO_CHUNK_FRAMES, engine_rate as f64);
            let music_gain: f64 = (atomic::load(&raw music_volume) as f64) / 100.0;
            var gain_index: i64 = 0;
            while gain_index < AUDIO_CHUNK_FRAMES {
                mix[gain_index] *= music_gain;
                gain_index += 1;
            }
        }
        if sfx_active {
            render(&mut sfx, &mut mix, AUDIO_CHUNK_FRAMES, engine_rate as f64);
            if !sfx.active {
                sfx_active = false
            }
        }
        index = 0;
        while index < AUDIO_CHUNK_FRAMES {
            var value: f64 = mix[index];
            if value > 1.0 {
                value = 1.0
            }
            if value < -1.0 {
                value = -1.0
            }
            let sample: i16 = (value * (AUDIO_SAMPLE_PEAK as f64)) as i16;
            let out_index: i64 = (batch_frames + index) * 2;
            samples[out_index] = sample;
            samples[out_index + 1] = sample;
            index += 1;
        }
        batch_frames += AUDIO_CHUNK_FRAMES;
        if batch_frames >= AUDIO_BATCH_FRAMES {
            // Write at least one hardware period per call: the deep-buffer
            // device on this class of hardware rejects writes smaller than
            // its period and reports XRUN (EPIPE) right away.
            var written: i64 = 0;
            var attempts: i64 = 0;
            while written < AUDIO_BATCH_FRAMES && attempts < 50 {
                let accepted: i64 = io::audio_write(
                    engine_fd,
                    &raw samples[written * 2],
                    AUDIO_BATCH_FRAMES - written
                );
                if accepted > 0 {
                    written += accepted
                } else if accepted < 0 {
                    written = AUDIO_BATCH_FRAMES
                } else {
                    thread::sleep_ms(1);
                }
                attempts += 1;
            }
            batch_frames = 0;
            if anchor_pending {
                var {anchor_now: i64 = 0, anchor_error: error? = null};
                anchor_now, anchor_error = time::now_ns();
                if anchor_error == null {
                    atomic::{
                        store(&raw engine_started_seq, current_seq),
                        store(&raw engine_anchor_ns, anchor_now),
                    }
                }
                anchor_pending = false;
            }
        }
        // Fill a couple of batches before pacing so the first delay never
        // lets the hardware consume all queued frames and report an underrun.
        var skip_pacing: bool = false;
        if prefill_chunks > 0 {
            prefill_chunks -= 1;
            if prefill_chunks > 0 {
                skip_pacing = true
            }
        }
        if !skip_pacing {
            // Absolute pacing keeps generation from running ahead of playback.
            var {now: i64 = 0, clock_error: error? = null};
            now, clock_error = time::now_ns();
            if clock_error == null {
                if next_ns == 0 {
                    next_ns = now
                }
                next_ns += engine_chunk_ns;
                if now < next_ns {
                    thread::sleep_ms((next_ns - now + 999999) / 1000000);
                } else if now > next_ns + 100000000 {
                    next_ns = now
                }
            } else {
                thread::sleep_ms(AUDIO_FALLBACK_SLEEP_MS);
            }
        }
    }
}
