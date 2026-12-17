// The soundtrack of Orb Drift.
//
// The engine is song-agnostic; this file owns the composition. Everything
// grows from one leitmotif in A minor: a call (A-C-E-D) answered by a stepwise
// fall (C-B-A). Menu, combat and boss are three arrangements of that theme.
//
// Each score is a flat i64 table documented by game::audio::chiptune:
// step time, steps, sections and style flags, followed by the section masks,
// chord roots, chord thirds, lead and bass tables. The three buffers are owned
// by main and live for the whole run.

use game::audio::chiptune::{
    CHANNEL_COUNT,
    DRUM_HAT,
    DRUM_KICK,
    DRUM_SNARE,
    FX_BEND,
    FX_PHASER,
    FX_PLUCK,
    FX_UNISON,
    FX_VIBRATO,
    LAYER_ARP,
    LAYER_BASS,
    LAYER_COUNTER,
    LAYER_DRUMS,
    LAYER_LEAD,
    LAYER_PADS,
    STEPS_PER_SECTION,
    STYLE_BACKBEAT_KICK,
    STYLE_DRIVE_KICK,
    STYLE_FULL_HATS,
    STYLE_SOFT_PADS,
    STYLE_SUB_DOUBLE,
    WAVE_PULSE,
    WAVE_SAW,
    WAVE_SINE,
    WAVE_TRIANGLE,
    request_score,
};

// Semitone names relative to A4 (0). Only the pitches used by the score are
// declared here; other compositions can declare whatever names they need.
const {
    A4: i64 = 0,
    B4: i64 = 2,
    C5: i64 = 3,
    D5: i64 = 5,
    E5: i64 = 7,
    F5: i64 = 8,
    G5: i64 = 10,
    A5: i64 = 12,
    C6: i64 = 15,
    D6: i64 = 17,
    E6: i64 = 19,
    G6: i64 = 22,
    F4: i64 = -4,
    G4: i64 = -2,
    E4: i64 = -5,
    AS4: i64 = 1,
    REST: i64 = -99
};

// Chord quality in semitones.
const {MINOR: i64 = 3, MAJOR: i64 = 4};

// Bass intervals relative to the current chord root.
const {
    BASS_ROOT: i64 = 0,
    BASS_THIRD: i64 = 3,
    BASS_FOURTH: i64 = 5,
    BASS_FIFTH: i64 = 7,
    BASS_SIXTH: i64 = 8,
    BASS_SEVENTH: i64 = 10,
    BASS_OCTAVE: i64 = 12
};

// Phrase bank order: A, A', B, B', development, cadence, intro, climax.
const {
    PHRASE_A: i64 = 0,
    PHRASE_A2: i64 = 1,
    PHRASE_B: i64 = 2,
    PHRASE_B2: i64 = 3,
    PHRASE_DEV: i64 = 4,
    PHRASE_CADENCE: i64 = 5,
    PHRASE_INTRO: i64 = 6,
    PHRASE_CLIMAX: i64 = 7
};

const {SECTIONS: i64 = 16, STEPS: i64 = 256, BANK_STEPS: i64 = 128};

const {MENU_STEP_US: i64 = 145000, COMBAT_STEP_US: i64 = 100000, BOSS_STEP_US: i64 = 88500};

// Monomorphized template helper: copy a contiguous table into a score buffer.
// It compiles to a single concrete loop for T = i64, with no dynamic dispatch.
@unsafe
fn append_table<T>(dst: &mut T[], source: *T, count: i64) {
    var index: i64 = 0;
    while index < count {
        dst.push(source[index]);
        index += 1;
    }
}

// Expand a 16-section form through the phrase bank into 256 score steps.
@unsafe
fn append_phrases(dst: &mut i64[], bank: *i64, form: *i64) {
    var step: i64 = 0;
    while step < STEPS {
        let phrase: i64 = form[step / STEPS_PER_SECTION];
        dst.push(bank[phrase * STEPS_PER_SECTION + step % STEPS_PER_SECTION]);
        step += 1;
    }
}

@unsafe
fn write_track_header(dst: &mut i64[], step_us: i64, flags: i64) {
    dst.{
        step_us |> push(),
        STEPS |> push(),
        SECTIONS |> push(),
        flags |> push(),
    }
}

@unsafe
fn append_sections(dst: &mut i64[], masks: *i64, chords: *i64, thirds: *i64) {
    let full_layers: i64 = LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_BASS | LAYER_COUNTER;
    var index: i64 = 0;
    while index < SECTIONS {
        dst.push(full_layers);
        index += 1;
    }
    dst |> append_table(chords, SECTIONS);
    dst |> append_table(thirds, SECTIONS);
}

fn append_fill(dst: &mut i64[], value: i64, count: i64) {
    var index: i64 = 0;
    while index < count {
        dst.push(value);
        index += 1;
    }
}

// Default per-channel wave, effect setup and enable flag. The editor writes
// these values directly into the score buffer, so changes are heard live.
fn write_config(dst: &mut i64[], pads_wave: i64, pads_fx: i64) {
    let {
        lead_fx: i64 = FX_VIBRATO | FX_UNISON,
        bass_fx: i64 = FX_PLUCK | FX_UNISON,
        drum_fx: i64 = FX_PLUCK | FX_BEND
    };
    dst.{
        WAVE_PULSE |> push(),
        WAVE_SAW |> push(),
        pads_wave |> push(),
        WAVE_PULSE |> push(),
        WAVE_SINE |> push(),
        WAVE_SAW |> push(),
        lead_fx |> push(),
        bass_fx |> push(),
        pads_fx |> push(),
        0 |> push(),
        drum_fx |> push(),
        FX_UNISON |> push(),
        1 |> push(),
        1 |> push(),
        1 |> push(),
        1 |> push(),
        1 |> push(),
        1 |> push(),
    }
}

// Build explicit note tables for all six channels in channel-major order:
// LEAD, BASS, PADS, ARP, DRUMS, COUNTER.
@unsafe
fn append_lead_bass_notes(
    dst: &mut i64[],
    lead_bank: *i64,
    bass_bank: *i64,
    form: *i64,
    masks: *i64) {
    var step: i64 = 0;
    while step < STEPS {
        let {
            section: i64 = step / STEPS_PER_SECTION,
            s: i64 = step % STEPS_PER_SECTION,
            phrase: i64 = form[section],
            value: i64 = lead_bank[phrase * STEPS_PER_SECTION + s]
        };
        if masks[section] & LAYER_LEAD != 0 {
            dst.push(value);
        } else {
            dst.push(REST);
        }
        step += 1;
    }
    step = 0;
    while step < STEPS {
        let {
            b_section: i64 = step / STEPS_PER_SECTION,
            b_s: i64 = step % STEPS_PER_SECTION,
            b_phrase: i64 = form[b_section],
            b_value: i64 = bass_bank[b_phrase * STEPS_PER_SECTION + b_s]
        };
        if masks[b_section] & LAYER_BASS != 0 {
            dst.push(b_value);
        } else {
            dst.push(REST);
        }
        step += 1;
    }
}

@unsafe
fn append_generated_notes(dst: &mut i64[], chords: *i64, thirds: *i64, masks: *i64, style: i64) {
    var step: i64 = 0;
    while step < STEPS {
        let {p_section: i64 = step / STEPS_PER_SECTION, p_s: i64 = step % STEPS_PER_SECTION};
        if masks[p_section] & LAYER_PADS != 0 && p_s % 4 == 0 {
            dst.push(chords[p_section] - 12);
        } else {
            dst.push(REST);
        }
        step += 1;
    }
    step = 0;
    while step < STEPS {
        let {
            a_section: i64 = step / STEPS_PER_SECTION,
            a_s: i64 = step % STEPS_PER_SECTION,
            a_third: i64 = thirds[a_section]
        };
        var shape: i64[8] = [0, a_third, 7, 12, 7, a_third, 0, 7];
        if masks[a_section] & LAYER_ARP != 0 {
            dst.push(chords[a_section] + 12 + shape[a_s % 8]);
        } else {
            dst.push(REST);
        }
        step += 1;
    }
    step = 0;
    while step < STEPS {
        let {d_section: i64 = step / STEPS_PER_SECTION, d_s: i64 = step % STEPS_PER_SECTION};
        var code: i64 = 0;
        if masks[d_section] & LAYER_DRUMS != 0 {
            var kick: bool = d_s == 0 || d_s == 8;
            if style & STYLE_DRIVE_KICK != 0 {
                kick = d_s % 2 == 0
            } else if style & STYLE_BACKBEAT_KICK != 0 {
                kick = d_s == 0 || d_s == 3 || d_s == 8 || d_s == 11
            }
            var snare: bool = d_s == 4 || d_s == 12;
            if d_section == SECTIONS - 1 && d_s >= 13 {
                snare = true
            }
            let hat: bool = d_s % 2 == 0 || style & STYLE_FULL_HATS != 0;
            if kick {
                code |= DRUM_KICK
            }
            if snare {
                code |= DRUM_SNARE
            }
            if hat {
                code |= DRUM_HAT
            }
        }
        dst.push(code);
        step += 1;
    }
}

@unsafe
fn append_counter_notes(dst: &mut i64[], lead_bank: *i64, form: *i64, masks: *i64) {
    var step: i64 = 0;
    while step < STEPS {
        let {
            c_section: i64 = step / STEPS_PER_SECTION,
            c_s: i64 = step % STEPS_PER_SECTION,
            c_phrase: i64 = form[c_section],
            c_value: i64 = lead_bank[c_phrase * STEPS_PER_SECTION + c_s]
        };
        if masks[c_section] & LAYER_COUNTER != 0 && c_value > -50 {
            dst.push(c_value - 5);
        } else {
            dst.push(REST);
        }
        step += 1;
    }
}

// Default lengths for every channel: pads hold four steps, the rest one.
fn append_lengths(dst: &mut i64[]) {
    var channel: i64 = 0;
    while channel < CHANNEL_COUNT {
        var step: i64 = 0;
        while step < STEPS {
            if channel == 2 && step % 4 == 0 {
                dst.push(4);
            } else {
                dst.push(1);
            }
            step += 1;
        }
        channel += 1;
    }
}

pub fn install(menu: &mut i64[], combat: &mut i64[], boss: &mut i64[]) {
    let lead_source: i64[128] = [A4,
        REST,
        C5,
        REST,
        E5,
        REST,
        D5,
        REST,
        C5,
        REST,
        B4,
        REST,
        A4,
        REST,
        REST,
        REST,
        A4,
        REST,
        C5,
        D5,
        E5,
        REST,
        F5,
        REST,
        E5,
        D5,
        C5,
        REST,
        B4,
        REST,
        A4,
        REST,
        A5,
        REST,
        G5,
        F5,
        E5,
        REST,
        D5,
        REST,
        F5,
        REST,
        E5,
        D5,
        C5,
        REST,
        B4,
        REST,
        A5,
        G5,
        F5,
        E5,
        D5,
        REST,
        C5,
        D5,
        E5,
        REST,
        F5,
        E5,
        D5,
        REST,
        C5,
        REST,
        C6,
        REST,
        D6,
        A5,
        G5,
        REST,
        F5,
        REST,
        E5,
        F5,
        G5,
        A5,
        C6,
        REST,
        D6,
        REST,
        A5,
        REST,
        G5,
        F5,
        E5,
        REST,
        D5,
        C5,
        B4,
        REST,
        A4,
        REST,
        REST,
        REST,
        REST,
        REST,
        REST,
        REST,
        REST,
        REST,
        A4,
        REST,
        REST,
        REST,
        E5,
        REST,
        REST,
        REST,
        C5,
        REST,
        REST,
        REST,
        A5,
        C6,
        E6,
        C6,
        A5,
        G5,
        E5,
        G5,
        A5,
        C6,
        E6,
        G6,
        E6,
        C6,
        A5,
        REST];
    let bass_source: i64[128] = [BASS_ROOT,
        REST,
        BASS_ROOT,
        REST,
        BASS_FIFTH,
        REST,
        BASS_ROOT,
        REST,
        BASS_ROOT,
        REST,
        BASS_FIFTH,
        REST,
        BASS_SEVENTH,
        REST,
        BASS_FIFTH,
        REST,
        BASS_ROOT,
        BASS_ROOT,
        REST,
        BASS_ROOT,
        BASS_FIFTH,
        REST,
        BASS_OCTAVE,
        REST,
        BASS_ROOT,
        REST,
        BASS_FIFTH,
        REST,
        BASS_FOURTH,
        REST,
        BASS_FIFTH,
        REST,
        BASS_ROOT,
        REST,
        BASS_ROOT,
        BASS_FIFTH,
        BASS_ROOT,
        REST,
        BASS_OCTAVE,
        REST,
        BASS_FOURTH,
        REST,
        BASS_FOURTH,
        BASS_FIFTH,
        BASS_ROOT,
        REST,
        BASS_FIFTH,
        REST,
        BASS_ROOT,
        BASS_ROOT,
        BASS_FIFTH,
        BASS_ROOT,
        BASS_FOURTH,
        REST,
        BASS_THIRD,
        REST,
        BASS_FIFTH,
        REST,
        BASS_SIXTH,
        BASS_FIFTH,
        BASS_FOURTH,
        REST,
        BASS_THIRD,
        REST,
        BASS_ROOT,
        BASS_ROOT,
        BASS_OCTAVE,
        BASS_ROOT,
        BASS_FIFTH,
        BASS_FIFTH,
        BASS_OCTAVE,
        BASS_FIFTH,
        BASS_FOURTH,
        BASS_FOURTH,
        BASS_OCTAVE,
        BASS_FOURTH,
        BASS_FIFTH,
        BASS_FIFTH,
        BASS_SEVENTH,
        BASS_FIFTH,
        BASS_ROOT,
        REST,
        BASS_ROOT,
        REST,
        BASS_FIFTH,
        REST,
        BASS_ROOT,
        REST,
        BASS_FOURTH,
        REST,
        BASS_FIFTH,
        REST,
        BASS_ROOT,
        REST,
        REST,
        REST,
        BASS_ROOT,
        REST,
        REST,
        REST,
        BASS_ROOT,
        REST,
        REST,
        REST,
        BASS_FIFTH,
        REST,
        REST,
        REST,
        BASS_ROOT,
        REST,
        REST,
        REST,
        BASS_ROOT,
        BASS_ROOT,
        BASS_OCTAVE,
        BASS_ROOT,
        BASS_FIFTH,
        BASS_FIFTH,
        BASS_OCTAVE,
        BASS_FIFTH,
        BASS_FOURTH,
        BASS_FOURTH,
        BASS_OCTAVE,
        BASS_FOURTH,
        BASS_FIFTH,
        BASS_FIFTH,
        BASS_SEVENTH,
        BASS_FIFTH];
    let menu_form: i64[16] = [PHRASE_INTRO,
        PHRASE_INTRO,
        PHRASE_A,
        PHRASE_A2,
        PHRASE_B,
        PHRASE_B2,
        PHRASE_DEV,
        PHRASE_CADENCE,
        PHRASE_A,
        PHRASE_A2,
        PHRASE_B,
        PHRASE_B2,
        PHRASE_CLIMAX,
        PHRASE_CLIMAX,
        PHRASE_CADENCE,
        PHRASE_INTRO];
    let combat_form: i64[16] = [PHRASE_A,
        PHRASE_A2,
        PHRASE_B,
        PHRASE_B2,
        PHRASE_A,
        PHRASE_A2,
        PHRASE_DEV,
        PHRASE_CADENCE,
        PHRASE_A,
        PHRASE_A2,
        PHRASE_B,
        PHRASE_B2,
        PHRASE_CLIMAX,
        PHRASE_CLIMAX,
        PHRASE_CADENCE,
        PHRASE_A];
    let boss_form: i64[16] = [PHRASE_A,
        PHRASE_A2,
        PHRASE_A,
        PHRASE_A2,
        PHRASE_B,
        PHRASE_B2,
        PHRASE_DEV,
        PHRASE_CADENCE,
        PHRASE_CLIMAX,
        PHRASE_CLIMAX,
        PHRASE_B,
        PHRASE_B2,
        PHRASE_DEV,
        PHRASE_CADENCE,
        PHRASE_CADENCE,
        PHRASE_A];
    let {
        menu_chords: i64[16] = [A4, A4, F4, C5, G4, F4, A4, E4, A4, A4, F4, C5, G4, F4, A4, E4],
        combat_chords: i64[16] = [A4, A4, F4, C5, G4, F4, A4, E4, A4, A4, F4, C5, G4, F4, A4, E4],
        boss_chords: i64[16] = [A4, AS4, F4, G4, C5, E4, A4, E4, A4, AS4, F4, G4, C5, E4, A4, E4]
    };
    let menu_thirds: i64[16] = [MINOR,
        MINOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MINOR,
        MAJOR,
        MINOR,
        MINOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MINOR,
        MAJOR];
    let combat_thirds: i64[16] = [MINOR,
        MINOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MINOR,
        MAJOR,
        MINOR,
        MINOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MINOR,
        MAJOR];
    let boss_thirds: i64[16] = [MINOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MINOR,
        MAJOR,
        MINOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MAJOR,
        MINOR,
        MAJOR];
    let menu_masks: i64[16] = [LAYER_PADS,
        LAYER_PADS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS];
    let combat_masks: i64[16] = [LAYER_DRUMS,
        LAYER_LEAD | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS];
    let boss_masks: i64[16] = [LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS,
        LAYER_LEAD | LAYER_PADS | LAYER_ARP | LAYER_DRUMS | LAYER_COUNTER,
        LAYER_LEAD | LAYER_PADS | LAYER_DRUMS];
    let {
        menu_style: i64 = STYLE_SOFT_PADS,
        combat_style: i64 = STYLE_BACKBEAT_KICK,
        boss_style: i64 = STYLE_DRIVE_KICK | STYLE_FULL_HATS | STYLE_SUB_DOUBLE
    };

    menu |> write_track_header(MENU_STEP_US, menu_style);
    menu |> append_sections(&raw menu_masks[0], &raw menu_chords[0], &raw menu_thirds[0]);
    menu |> append_lead_bass_notes(&raw lead_source[0],
        &raw bass_source[0],
        &raw menu_form[0],
        &raw menu_masks[0]);
    menu |> append_generated_notes(&raw menu_chords[0],
        &raw menu_thirds[0],
        &raw menu_masks[0],
        menu_style);
    menu |> append_counter_notes(&raw lead_source[0], &raw menu_form[0], &raw menu_masks[0]);
    menu |> append_lengths();
    menu |> append_fill(0, STEPS * CHANNEL_COUNT);
    menu |> write_config(WAVE_TRIANGLE, FX_PHASER);
    combat |> write_track_header(COMBAT_STEP_US, combat_style);
    combat |> append_sections(&raw combat_masks[0], &raw combat_chords[0], &raw combat_thirds[0]);
    combat |> append_lead_bass_notes(&raw lead_source[0],
        &raw bass_source[0],
        &raw combat_form[0],
        &raw combat_masks[0]);
    combat |> append_generated_notes(&raw combat_chords[0],
        &raw combat_thirds[0],
        &raw combat_masks[0],
        combat_style);
    combat |> append_counter_notes(&raw lead_source[0], &raw combat_form[0], &raw combat_masks[0]);
    combat |> append_lengths();
    combat |> append_fill(0, STEPS * CHANNEL_COUNT);
    combat |> write_config(WAVE_SAW, FX_PLUCK | FX_UNISON);
    boss |> write_track_header(BOSS_STEP_US, boss_style);
    boss |> append_sections(&raw boss_masks[0], &raw boss_chords[0], &raw boss_thirds[0]);
    boss |> append_lead_bass_notes(&raw lead_source[0],
        &raw bass_source[0],
        &raw boss_form[0],
        &raw boss_masks[0]);
    boss |> append_generated_notes(&raw boss_chords[0],
        &raw boss_thirds[0],
        &raw boss_masks[0],
        boss_style);
    boss |> append_counter_notes(&raw lead_source[0], &raw boss_form[0], &raw boss_masks[0]);
    boss |> append_lengths();
    boss |> append_fill(0, STEPS * CHANNEL_COUNT);
    boss |> write_config(WAVE_SAW, FX_PLUCK | FX_UNISON);

    0 |> request_score(menu.as_ptr(), STEPS);
    1 |> request_score(combat.as_ptr(), STEPS);
    2 |> request_score(boss.as_ptr(), STEPS);
}
