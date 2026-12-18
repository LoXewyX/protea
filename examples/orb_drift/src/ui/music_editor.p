// Music editor: a tracker-style view of the three score tables.
// Edit notes and their lengths on every channel, switch channels on or off
// globally, pick any synth wave as instrument, set per-channel effects and
// override the effect of each note. BPM is editable per track. PLAY previews
// the edited score live; the view follows the playing section while music runs.

use std::{array::new as arr, gfx::{mix, rgb}, math::sin};

use game::{
    ACTION_ACCEPT,
    ACTION_AKIMBO,
    ACTION_CANCEL,
    ACTION_DELETE,
    ACTION_UNDO,
    ACTION_REDO,
    ACTION_COPY,
    ACTION_CUT,
    ACTION_SPACE,
    ACTION_DOWN,
    ACTION_FIRE_DOWN,
    ACTION_FIRE_LEFT,
    ACTION_FIRE_RIGHT,
    ACTION_FIRE_UP,
    ACTION_LEFT,
    ACTION_MENU,
    ACTION_PAUSE,
    ACTION_RIGHT,
    ACTION_UP,
    ACTION_USE,
    ACTION_SELECT_ALL,
    ACTION_DESELECT,
    ACTION_WEAPON_1,
    ACTION_WEAPON_2,
    ACTION_WEAPON_3,
    App,
    audio::chiptune::{
        CHANNEL_COUNT,
        CH_ARP,
        CH_BASS,
        CH_COUNTER,
        CH_DRUMS,
        CH_LEAD,
        CH_PADS,
        DRUM_HAT,
        DRUM_KICK,
        DRUM_SNARE,
        FX_BEND,
        FX_PHASER,
        FX_PLUCK,
        FX_UNISON,
        FX_VIBRATO,
        MAX_NOTE_LEN,
        NOTE_FX_INHERIT,
        NOTE_WAVE_INHERIT,
        NOTE_REST,
        SCORE_CONFIG_DRUM_WAVES,
        SCORE_CONFIG_ENABLE,
        SCORE_CONFIG_FX,
        SCORE_CONFIG_SIZE,
        SCORE_CONFIG_WAVES,
        SCORE_FLAGS,
        SCORE_HEADER,
        SCORE_SECTIONS,
        SCORE_STEP_US,
        SCORE_STEPS,
        STEPS_PER_SECTION,
    },
    clock_seconds,
    music_anchor_seconds,
    music_request_token,
    music_started_token,
    number_width,
    text_width,
    SCENE_MENU,
};

use orb_drift::{core::{HEIGHT, WIDTH, World}, framework::audio, music};

const {
    EDITOR_MAX_SECTIONS: i64 = 32,
    EDITOR_FULL_MASK: i64 = 63,
    EDITOR_HIGH_PITCH: i64 = 60,
    EDITOR_LOW_PITCH: i64 = -48,
    EDITOR_ROWS: i64 = 109,
    EDITOR_VISIBLE_ROWS: i64 = 50,
    EDITOR_CELL_W: i64 = 44,
    EDITOR_CELL_H: i64 = 8,
    EDITOR_GRID_X: i64 = 100,
    EDITOR_GRID_Y: i64 = 220,
    EDITOR_DRUM_ROWS: i64 = 3,
    EDITOR_DRUM_H: i64 = 134,
    EDITOR_DRUM_CELL_H: i64 = 132,
    EDITOR_SB_X: i64 = 807,
    EDITOR_SB_W: i64 = 9,
    EDITOR_REPEAT_DELAY: f64 = 0.34,
    EDITOR_REPEAT_RATE: f64 = 0.055,
    EDITOR_SEL_CELLS: i64 = 1744,
    EDITOR_CHANNELS: i64 = 6,
    EDITOR_WAVES: i64 = 6,
    EDITOR_EFFECTS: i64 = 5,
    EDITOR_MIN_BPM: i64 = 40,
    EDITOR_MAX_BPM: i64 = 240,
    EDITOR_HISTORY_DEPTH: i64 = 12,
    EDITOR_SCORE_SIZE: i64 = 12800,
    ICON_START: i64 = 0,
    ICON_PLAY: i64 = 1,
    ICON_STOP: i64 = 2,
    ICON_UNDO: i64 = 3,
    ICON_REDO: i64 = 4,
    ICON_MUTE: i64 = 5,
    ICON_UNMUTE: i64 = 6,
    ICON_CLEAR: i64 = 7,
    ICON_UP: i64 = 8,
    ICON_DOWN: i64 = 9,
    ICON_DEL: i64 = 10,
    ICON_COPY: i64 = 11,
    ICON_CUT: i64 = 12,
    ICON_PASTE: i64 = 13
};

fn track_name(track: i64) -> &str {
    match track {
        0 => "MENU",
        1 => "COMBAT",
        _ => "BOSS",
    }
}

fn track_color(track: i64) -> u32 {
    match track {
        0 => rgb(255, 110, 220),
        1 => rgb(110, 255, 140),
        _ => rgb(132, 255, 96),
    }
}

fn switch_editor_track(app: &mut App, w: &mut World, track: i64) {
    let was_playing: bool = w.editor_playing;
    w.editor_track = track;
    w.editor_playing = was_playing;
    w.editor_sel_on = false;
    w.editor_sel_dragging = false;
    w.editor_hist_count = 0;
    w.editor_hist_pos = 0;
    w.editor_solo_active = false;
    w.editor_solo_channel = -1;
    clear_selection(w);
    if was_playing {
        w.editor_play_start = 0.0;
        w.editor_section = 0;
        w.editor_col = 0;
        audio::editor_music_from(app, track, 0);
        w.editor_play_token = music_request_token();
    } else {
        w.editor_play_start = 0.0;
        w.editor_play_token = 0
    }
}

// Seconds elapsed since step 0 of the current playback, measured from the
// moment the audio worker really started playing. Returns -1 while the request
// has not started yet.
fn editor_elapsed_seconds(w: &World) -> f64 {
    if w.editor_play_token != music_started_token() {
        ret -1.0
    }
    let anchor: f64 = music_anchor_seconds();
    if anchor <= 0.0 {
        ret -1.0
    }
    clock_seconds() - anchor + w.editor_play_start
}

fn current_play_step(w: &World, score: &i64[]) -> i64 {
    if !w.editor_playing {
        ret -1
    }
    let steps: i64 = (*score)[SCORE_STEPS];
    if steps <= 0 {
        ret -1
    }
    var {step_us: i64 = (*score)[SCORE_STEP_US], step_seconds: f64 = (step_us as f64) / 1000000.0};
    if step_seconds <= 0.001 {
        step_seconds = 0.2
    }
    var elapsed: f64 = editor_elapsed_seconds(w);
    if elapsed < 0.0 {
        ret -1
    }
    ((elapsed / step_seconds) as i64) % steps
}

// Re-request the track from the current playhead without moving it, so edits
// like channel solo apply while playback keeps its position.
fn resync_editor_audio(app: &mut App, w: &mut World, score: &i64[]) {
    let current_step: i64 = current_play_step(w, score);
    if current_step < 0 {
        ret
    }
    let step_us: i64 = (*score)[SCORE_STEP_US];
    var step_seconds: f64 = (step_us as f64) / 1000000.0;
    if step_seconds <= 0.001 {
        step_seconds = 0.2
    }
    w.editor_play_start = current_step as f64 * step_seconds;
    audio::editor_music_from(app, w.editor_track, current_step);
    w.editor_play_token = music_request_token();
}

// Move the playhead to the start of a section. While playing, playback jumps
// to the beginning of that section instead of ignoring the click.
fn seek_editor_section(app: &mut App, w: &mut World, score: &i64[], section: i64) {
    let sections: i64 = (*score)[SCORE_SECTIONS];
    if sections <= 0 {
        ret
    }
    var target: i64 = section;
    if target < 0 { target = 0 }
    if target >= sections { target = sections - 1 }
    w.editor_section = target;
    w.editor_col = 0;
    w.editor_sel_on = false;
    w.editor_sel_dragging = false;
    if w.editor_playing {
        let steps: i64 = (*score)[SCORE_STEPS];
        if steps <= 0 {
            ret
        }
        var {
            step_us: i64 = (*score)[SCORE_STEP_US],
            step_seconds: f64 = (step_us as f64) / 1000000.0
        };
        if step_seconds <= 0.001 {
            step_seconds = 0.2
        }
        var start_step: i64 = target * STEPS_PER_SECTION;
        if start_step < 0 { start_step = 0 }
        if start_step >= steps { start_step = steps - 1 }
        w.editor_play_start = start_step as f64 * step_seconds;
        audio::editor_music_from(app, w.editor_track, start_step);
        w.editor_play_token = music_request_token();
    }
}

fn channel_name(channel: i64) -> &str {
    match channel {
        CH_LEAD => "LEAD",
        CH_BASS => "BASS",
        CH_PADS => "PADS",
        CH_ARP => "ARP",
        CH_DRUMS => "DRUMS",
        _ => "COUNTER",
    }
}

fn channel_color(channel: i64) -> u32 {
    match channel {
        CH_LEAD => rgb(255, 124, 232),
        CH_BASS => rgb(96, 255, 186),
        CH_PADS => rgb(168, 132, 240),
        CH_ARP => rgb(210, 255, 120),
        CH_DRUMS => rgb(110, 255, 96),
        _ => rgb(255, 120, 176),
    }
}

fn wave_name(wave: i64) -> &str {
    match wave {
        0 => "SQR",
        1 => "PUL",
        2 => "SAW",
        3 => "TRI",
        4 => "SIN",
        _ => "NOI",
    }
}

fn effect_name(index: i64) -> &str {
    match index {
        0 => "PLK",
        1 => "BND",
        2 => "VIB",
        3 => "UNI",
        _ => "PHA",
    }
}

fn effect_bit(index: i64) -> i64 {
    match index {
        0 => FX_PLUCK,
        1 => FX_BEND,
        2 => FX_VIBRATO,
        3 => FX_UNISON,
        _ => FX_PHASER,
    }
}

fn is_pitched(channel: i64) -> bool {
    channel != CH_DRUMS
}

fn drum_name(row: i64) -> &str {
    match row {
        0 => "KICK",
        1 => "SNARE",
        _ => "HAT",
    }
}

fn drum_bit(row: i64) -> i64 {
    match row {
        0 => DRUM_KICK,
        1 => DRUM_SNARE,
        2 => DRUM_HAT,
        _ => 0,
    }
}

fn notes_offset(score: &i64[]) -> i64 {
    SCORE_HEADER + (*score)[SCORE_SECTIONS] * 3
}

fn lengths_offset(score: &i64[]) -> i64 {
    notes_offset(score) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn note_fx_offset(score: &i64[]) -> i64 {
    lengths_offset(score) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn note_wave_offset(score: &i64[]) -> i64 {
    note_fx_offset(score) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn config_offset(score: &i64[]) -> i64 {
    note_wave_offset(score) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn note_index(score: &i64[], channel: i64, step: i64) -> i64 {
    notes_offset(score) + channel * (*score)[SCORE_STEPS] + step
}

fn length_index(score: &i64[], channel: i64, step: i64) -> i64 {
    lengths_offset(score) + channel * (*score)[SCORE_STEPS] + step
}

fn fx_index(score: &i64[], channel: i64, step: i64) -> i64 {
    note_fx_offset(score) + channel * (*score)[SCORE_STEPS] + step
}

fn note_wave_index(score: &i64[], channel: i64, step: i64) -> i64 {
    note_wave_offset(score) + channel * (*score)[SCORE_STEPS] + step
}

fn note_wave_raw(score: &i64[], channel: i64, step: i64) -> i64 {
    (*score)[note_wave_index(score, channel, step)]
}

fn set_note_wave_raw(score: &mut i64[], channel: i64, step: i64, value: i64) {
    let index: i64 = note_wave_index(score, channel, step);
    (*score)[index] = value;
}

fn note_wave_effective(score: &i64[], channel: i64, step: i64) -> i64 {
    let raw: i64 = note_wave_raw(score, channel, step);
    if raw > NOTE_WAVE_INHERIT {
        ret raw - 1
    }
    channel_wave(score, channel)
}

fn note_wave_effective_row(score: &i64[], channel: i64, step: i64, row: i64) -> i64 {
    let raw: i64 = note_wave_raw(score, channel, step);
    if raw > NOTE_WAVE_INHERIT {
        ret raw - 1
    }
    if channel == CH_DRUMS {
        ret drum_wave(score, row)
    }
    channel_wave(score, channel)
}

fn note_at(score: &i64[], channel: i64, step: i64) -> i64 {
    let index: i64 = note_index(score, channel, step);
    (*score)[index]
}

fn set_note(score: &mut i64[], channel: i64, step: i64, value: i64) {
    let index: i64 = note_index(score, channel, step);
    (*score)[index] = value;
}

fn note_length(score: &i64[], channel: i64, step: i64) -> i64 {
    if !(is_pitched(channel)) {
        ret 1
    }
    var value: i64 = (*score)[length_index(score, channel, step)];
    if value < 1 {
        value = 1
    }
    if value > MAX_NOTE_LEN {
        value = MAX_NOTE_LEN
    }
    value
}

fn set_note_length(score: &mut i64[], channel: i64, step: i64, value: i64) {
    if !(is_pitched(channel)) {
        ret
    }
    var next: i64 = value;
    if next < 1 {
        next = 1
    }
    if next > MAX_NOTE_LEN {
        next = MAX_NOTE_LEN
    }
    let index: i64 = length_index(score, channel, step);
    (*score)[index] = next;
}

fn note_fx_raw(score: &i64[], channel: i64, step: i64) -> i64 {
    (*score)[fx_index(score, channel, step)]
}

fn set_note_fx_raw(score: &mut i64[], channel: i64, step: i64, value: i64) {
    let index: i64 = fx_index(score, channel, step);
    (*score)[index] = value;
}

fn channel_wave(score: &i64[], channel: i64) -> i64 {
    (*score)[config_offset(score) + SCORE_CONFIG_WAVES + channel]
}

fn set_channel_wave(score: &mut i64[], channel: i64, wave: i64) {
    let index: i64 = config_offset(score) + SCORE_CONFIG_WAVES + channel;
    (*score)[index] = wave;
}

fn drum_wave(score: &i64[], row: i64) -> i64 {
    (*score)[config_offset(score) + SCORE_CONFIG_DRUM_WAVES + row]
}

fn set_drum_wave(score: &mut i64[], row: i64, wave: i64) {
    let index: i64 = config_offset(score) + SCORE_CONFIG_DRUM_WAVES + row;
    (*score)[index] = wave;
}

fn channel_fx(score: &i64[], channel: i64) -> i64 {
    (*score)[config_offset(score) + SCORE_CONFIG_FX + channel]
}

fn toggle_channel_fx(score: &mut i64[], channel: i64, bit: i64) {
    let {
        index: i64 = config_offset(score) + SCORE_CONFIG_FX + channel,
        current: i64 = (*score)[index]
    };
    if current & bit != 0 {
        (*score)[index] = current & 0 - 1 - bit
    } else {
        (*score)[index] = current | bit
    }
}

fn channel_enabled(score: &i64[], channel: i64) -> bool {
    (*score)[config_offset(score) + SCORE_CONFIG_ENABLE + channel] != 0
}

fn set_channel_enabled(score: &mut i64[], channel: i64, enabled: bool) {
    let index: i64 = config_offset(score) + SCORE_CONFIG_ENABLE + channel;
    (*score)[index] = if enabled { 1 } else { 0 };
}

fn toggle_channel_enabled(score: &mut i64[], channel: i64) {
    let current: bool = channel_enabled(score, channel);
    set_channel_enabled(score, channel, !current);
}

fn note_fx_effective(score: &i64[], channel: i64, step: i64) -> i64 {
    let raw: i64 = note_fx_raw(score, channel, step);
    if raw > NOTE_FX_INHERIT {
        ret raw - 1
    }
    channel_fx(score, channel)
}

fn note_fx_custom(score: &i64[], channel: i64, step: i64) -> bool {
    note_fx_raw(score, channel, step) > NOTE_FX_INHERIT
}

fn toggle_note_fx(score: &mut i64[], channel: i64, step: i64, bit: i64) {
    let effective: i64 = note_fx_effective(score, channel, step);
    set_step_fx_bit(score, channel, step, bit, effective & bit == 0);
}

fn apply_target_fx(score: &mut i64[], w: &World, channel: i64, bit: i64) {
    let add: bool = target_fx_state(score, w, channel, bit) != 2;
    if selection_any(w) {
        var col: i64 = 0;
        while col < 16 {
            if selected_step_has_note(w, score, channel, col) {
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                set_step_fx_bit(score, channel, step, bit, add);
            }
            col += 1;
        }
        ret;
    }
    if cursor_cell_has_note(w, score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        set_step_fx_bit(score, channel, cursor_step, bit, add);
    }
}

fn target_note_wave_state(score: &i64[], w: &World, channel: i64, wave: i64) -> i64 {
    if selection_any(w) {
        var {total: i64 = 0, all_same: bool = true, all_custom: bool = true, col: i64 = 0};
        while col < 16 {
            if selected_step_has_note(w, score, channel, col) {
                total += 1;
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                if note_wave_effective_row(score, channel, step, w.editor_row) != wave {
                    all_same = false
                }
                if note_wave_raw(score, channel, step) <= NOTE_WAVE_INHERIT {
                    all_custom = false
                }
            }
            col += 1;
        }
        if total == 0 { ret 0 }
        if !all_same { ret 0 }
        if all_custom { ret 2 }
        ret 1;
    }
    if cursor_cell_has_note(w, score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        if note_wave_effective_row(score, channel, cursor_step, w.editor_row) == wave {
            if note_wave_raw(score, channel, cursor_step) > NOTE_WAVE_INHERIT {
                ret 2
            }
            ret 1;
        }
    }
    0
}

fn apply_target_note_wave(score: &mut i64[], w: &World, channel: i64, wave: i64) {
    let stored: i64 = if target_note_wave_state(score, w, channel, wave) == 2 {
        NOTE_WAVE_INHERIT
    } else {
        wave + 1
    };
    if selection_any(w) {
        var col: i64 = 0;
        while col < 16 {
            if selected_step_has_note(w, score, channel, col) {
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                set_note_wave_raw(score, channel, step, stored);
            }
            col += 1;
        }
        ret;
    }
    if cursor_cell_has_note(w, score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        set_note_wave_raw(score, channel, cursor_step, stored);
    }
}

fn reset_target_fx(score: &mut i64[], w: &World, channel: i64) {
    if selection_any(w) {
        var col: i64 = 0;
        while col < 16 {
            if selected_step_has_note(w, score, channel, col) {
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                reset_note_fx(score, channel, step);
            }
            col += 1;
        }
        ret;
    }
    if cursor_cell_has_note(w, score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        reset_note_fx(score, channel, cursor_step);
    }
}

fn delete_selection(score: &mut i64[], w: &mut World, channel: i64) {
    if !(selection_any(w)) { ret }
    let {section_first: i64 = w.editor_section * STEPS_PER_SECTION};
    var col: i64 = 0;
    while col < 16 {
        let step: i64 = section_first + col;
        if channel == CH_DRUMS {
            var {code: i64 = note_at(score, channel, step), row: i64 = 0, changed: bool = false};
            while row < EDITOR_DRUM_ROWS {
                if note_selected_at(w, score, channel, col, row) {
                    let bit: i64 = drum_bit(row);
                    code &= 0 - 1 - bit;
                    changed = true;
                }
                row += 1;
            }
            if changed {
                set_note(score, channel, step, code);
            }
        } else {
            let value: i64 = note_at(score, channel, step);
            if value != NOTE_REST {
                let note_row: i64 = EDITOR_HIGH_PITCH - value;
                if note_selected_at(w, score, channel, col, note_row) {
                    set_note(score, channel, step, NOTE_REST);
                    set_note_length(score, channel, step, 1);
                    set_note_fx_raw(score, channel, step, NOTE_FX_INHERIT);
                    set_note_wave_raw(score, channel, step, NOTE_WAVE_INHERIT);
                }
            }
        }
        col += 1;
    }
    clear_selection(w);
}

fn delete_note(score: &mut i64[], channel: i64, step: i64, row: i64) {
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret }
    if channel == CH_DRUMS {
        var code: i64 = note_at(score, channel, step);
        let bit: i64 = drum_bit(row);
        code &= 0 - 1 - bit;
        set_note(score, channel, step, code);
        ret;
    }
    set_note(score, channel, step, NOTE_REST);
    set_note_length(score, channel, step, 1);
    set_note_fx_raw(score, channel, step, NOTE_FX_INHERIT);
    set_note_wave_raw(score, channel, step, NOTE_WAVE_INHERIT);
}

fn ensure_history(w: &mut World, score: &i64[]) {
    if w.editor_hist_count > 0 { ret }
    var i: i64 = 0;
    while i < EDITOR_SCORE_SIZE {
        if i < len(*score) {
            w.editor_hist[0 * EDITOR_SCORE_SIZE + i] = (*score)[i]
        } else {
            w.editor_hist[0 * EDITOR_SCORE_SIZE + i] = 0
        }
        i += 1;
    }
    w.editor_hist_count = 1;
    w.editor_hist_pos = 0;
}

fn commit_edit(w: &mut World, score: &i64[]) {
    ensure_history(w, score);
    w.editor_hist_count = w.editor_hist_pos + 1;
    if w.editor_hist_count >= EDITOR_HISTORY_DEPTH {
        var slot: i64 = 0;
        while slot + 1 < EDITOR_HISTORY_DEPTH {
            var i: i64 = 0;
            while i < EDITOR_SCORE_SIZE {
                w.editor_hist[slot * EDITOR_SCORE_SIZE + i] = w.editor_hist[(slot + 1) * EDITOR_SCORE_SIZE + i];
                i += 1;
            }
            slot += 1;
        }
        w.editor_hist_count = EDITOR_HISTORY_DEPTH - 1;
        w.editor_hist_pos = w.editor_hist_count - 1;
    }
    var j: i64 = 0;
    while j < EDITOR_SCORE_SIZE {
        if j < len(*score) {
            w.editor_hist[w.editor_hist_count * EDITOR_SCORE_SIZE + j] = (*score)[j]
        } else {
            w.editor_hist[w.editor_hist_count * EDITOR_SCORE_SIZE + j] = 0
        }
        j += 1;
    }
    w.editor_hist_count += 1;
    w.editor_hist_pos = w.editor_hist_count - 1;
}

fn undo_history(w: &mut World, score: &mut i64[]) -> bool {
    ensure_history(w, score);
    if w.editor_hist_pos <= 0 { ret false }
    w.editor_hist_pos -= 1;
    var i: i64 = 0;
    while i < EDITOR_SCORE_SIZE {
        if i < len(*score) {
            (*score)[i] = w.editor_hist[w.editor_hist_pos * EDITOR_SCORE_SIZE + i]
        }
        i += 1;
    }
    true
}

fn redo_history(w: &mut World, score: &mut i64[]) -> bool {
    ensure_history(w, score);
    if w.editor_hist_pos >= w.editor_hist_count - 1 { ret false }
    w.editor_hist_pos += 1;
    var i: i64 = 0;
    while i < EDITOR_SCORE_SIZE {
        if i < len(*score) {
            (*score)[i] = w.editor_hist[w.editor_hist_pos * EDITOR_SCORE_SIZE + i]
        }
        i += 1;
    }
    true
}

fn move_selection(score: &mut i64[], w: &mut World, channel: i64, row_delta: i64) -> bool {
    if !(selection_any(w)) || row_delta == 0 { ret false }
    let {section_first: i64 = w.editor_section * STEPS_PER_SECTION};
    if channel == CH_DRUMS {
        var {valid_d: bool = true, col_chk_d: i64 = 0};
        while col_chk_d < 16 && valid_d {
            var row_chk_d: i64 = 0;
            while row_chk_d < EDITOR_DRUM_ROWS {
                if note_selected_at(w, score, channel, col_chk_d, row_chk_d) {
                    let new_row_d: i64 = row_chk_d + row_delta;
                    if new_row_d < 0 || new_row_d >= EDITOR_DRUM_ROWS {
                        valid_d = false
                    }
                }
                row_chk_d += 1;
            }
            col_chk_d += 1;
        }
        if !valid_d { ret false }
        var col_d: i64 = 0;
        while col_d < 16 {
            let {
                step_d: i64 = section_first + col_d,
                code_d: i64 = note_at(score, channel, step_d)
            };
            var {old_mask_d: i64 = 0, new_bits_d: i64 = 0, moved_d: bool = false};
            var row_d: i64 = 0;
            while row_d < EDITOR_DRUM_ROWS {
                if note_selected_at(w, score, channel, col_d, row_d) {
                    let bit_d: i64 = drum_bit(row_d);
                    old_mask_d |= bit_d;
                    if row_delta < 0 {
                        new_bits_d |= bit_d / 2
                    } else {
                        new_bits_d |= bit_d * 2
                    }
                    moved_d = true;
                    w.editor_sel_cells[sel_idx(col_d, row_d)] = false;
                }
                row_d += 1;
            }
            if moved_d {
                set_note(score, channel, step_d, code_d & 0 - 1 - old_mask_d | new_bits_d);
                row_d = 0;
                while row_d < EDITOR_DRUM_ROWS {
                    if new_bits_d & drum_bit(row_d) != 0 {
                        w.editor_sel_cells[sel_idx(col_d, row_d)] = true
                    }
                    row_d += 1;
                }
            }
            col_d += 1;
        }
        var new_cursor_d: i64 = w.editor_row + row_delta;
        if new_cursor_d < 0 { new_cursor_d = 0 }
        if new_cursor_d >= EDITOR_DRUM_ROWS { new_cursor_d = EDITOR_DRUM_ROWS - 1 }
        w.editor_row = new_cursor_d;
        ret true;
    }
    // Validate only the notes that are actually selected. They may leave the
    // visible scroll window, but never the A0..A9 pitch range.
    var {valid_p: bool = true, col_chk_p: i64 = 0};
    while col_chk_p < 16 && valid_p {
        let {
            step_chk_p: i64 = section_first + col_chk_p,
            value_chk_p: i64 = note_at(score, channel, step_chk_p)
        };
        if value_chk_p != NOTE_REST {
            let old_row_p: i64 = EDITOR_HIGH_PITCH - value_chk_p;
            if note_selected_at(w, score, channel, col_chk_p, old_row_p) {
                let new_row_p: i64 = old_row_p + row_delta;
                if new_row_p < 0 || new_row_p >= EDITOR_ROWS {
                    valid_p = false
                }
            }
        }
        col_chk_p += 1;
    }
    if !valid_p { ret false }
    let pitch_delta: i64 = 0 - row_delta;
    var col_p: i64 = 0;
    while col_p < 16 {
        let {step_p: i64 = section_first + col_p, value_p: i64 = note_at(score, channel, step_p)};
        if value_p != NOTE_REST {
            let old_row_m: i64 = EDITOR_HIGH_PITCH - value_p;
            if note_selected_at(w, score, channel, col_p, old_row_m) {
                let new_row_m: i64 = old_row_m + row_delta;
                set_note(score, channel, step_p, value_p + pitch_delta);
                w.editor_sel_cells[sel_idx(col_p, old_row_m)] = false;
                w.editor_sel_cells[sel_idx(col_p, new_row_m)] = true;
            }
        }
        col_p += 1;
    }
    var new_cursor_p: i64 = w.editor_row + row_delta;
    if new_cursor_p < 0 { new_cursor_p = 0 }
    if new_cursor_p >= EDITOR_ROWS { new_cursor_p = EDITOR_ROWS - 1 }
    w.editor_row = new_cursor_p;
    ensure_row_visible(w);
    true
}

fn copy_selection(score: &i64[], w: &mut World, channel: i64) -> bool {
    if !(selection_any(w)) { ret false }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var {
        col_lo: i64 = 16,
        col_hi: i64 = -1,
        row_lo: i64 = EDITOR_ROWS,
        row_hi: i64 = -1,
        found: i64 = 0
    };
    var col_find: i64 = 0;
    while col_find < 16 {
        let step_find: i64 = section_first + col_find;
        if step_find >= 0 && step_find < steps {
            if channel == CH_DRUMS {
                var row_find: i64 = 0;
                while row_find < EDITOR_DRUM_ROWS {
                    if note_selected_at(w, score, channel, col_find, row_find) {
                        found += 1;
                        if col_find < col_lo { col_lo = col_find }
                        if col_find > col_hi { col_hi = col_find }
                        if row_find < row_lo { row_lo = row_find }
                        if row_find > row_hi { row_hi = row_find }
                    }
                    row_find += 1;
                }
            } else {
                let value_find: i64 = note_at(score, channel, step_find);
                if value_find != NOTE_REST {
                    let note_row: i64 = EDITOR_HIGH_PITCH - value_find;
                    if note_selected_at(w, score, channel, col_find, note_row) {
                        found += 1;
                        if col_find < col_lo { col_lo = col_find }
                        if col_find > col_hi { col_hi = col_find }
                        if note_row < row_lo { row_lo = note_row }
                        if note_row > row_hi { row_hi = note_row }
                    }
                }
            }
        }
        col_find += 1;
    }
    if found == 0 { ret false }
    var clear_index: i64 = 0;
    while clear_index < EDITOR_SEL_CELLS {
        w.editor_clip_code[clear_index] = NOTE_REST;
        w.editor_clip_len[clear_index] = 1;
        w.editor_clip_fx[clear_index] = NOTE_FX_INHERIT;
        w.editor_clip_wave[clear_index] = NOTE_WAVE_INHERIT;
        clear_index += 1;
    }
    w.editor_clip_on = true;
    w.editor_clip_drum = channel == CH_DRUMS;
    let {clip_w: i64 = col_hi - col_lo + 1, clip_h: i64 = row_hi - row_lo + 1};
    w.editor_clip_w = clip_w;
    w.editor_clip_h = clip_h;
    var {col: i64 = col_lo, copied: i64 = 0};
    while col <= col_hi {
        let step: i64 = section_first + col;
        if step >= 0 && step < steps {
            let c: i64 = col - col_lo;
            if channel == CH_DRUMS {
                var row: i64 = row_lo;
                while row <= row_hi {
                    if note_selected_at(w, score, channel, col, row) {
                        let idx_d: i64 = c * clip_h + row - row_lo;
                        w.editor_clip_code[idx_d] = 1;
                        copied += 1;
                    }
                    row += 1;
                }
            } else {
                let value: i64 = note_at(score, channel, step);
                if value != NOTE_REST {
                    let note_row_c: i64 = EDITOR_HIGH_PITCH - value;
                    if note_selected_at(w, score, channel, col, note_row_c) {
                        let idx_c: i64 = c * clip_h + note_row_c - row_lo;
                        w.editor_clip_code[idx_c] = value;
                        w.editor_clip_len[idx_c] = note_length(score, channel, step);
                        w.editor_clip_fx[idx_c] = note_fx_raw(score, channel, step);
                        w.editor_clip_wave[idx_c] = note_wave_raw(score, channel, step);
                        copied += 1;
                    }
                }
            }
        }
        col += 1;
    }
    copied > 0
}

fn paste_clipboard(score: &mut i64[], w: &mut World, channel: i64) -> bool {
    if !w.editor_clip_on { ret false }
    let {drum_channel: bool = channel == CH_DRUMS, clip_drum: bool = w.editor_clip_drum};
    if drum_channel != clip_drum { ret false }
    let {
        clip_w: i64 = w.editor_clip_w,
        clip_h: i64 = w.editor_clip_h,
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    if clip_w <= 0 || clip_h <= 0 { ret false }
    var {c: i64 = 0, changed: bool = false};
    while c < clip_w {
        let target_col: i64 = w.editor_col + c;
        if target_col >= 0 && target_col < 16 {
            let step: i64 = section_first + target_col;
            if step >= 0 && step < steps {
                if channel == CH_DRUMS {
                    var dr: i64 = 0;
                    while dr < clip_h {
                        let target_row: i64 = w.editor_row + dr;
                        if target_row >= 0 && target_row < EDITOR_DRUM_ROWS {
                            if w.editor_clip_code[c * clip_h + dr] != 0 {
                                let {
                                    bit: i64 = drum_bit(target_row),
                                    code: i64 = note_at(score, channel, step)
                                };
                                set_note(score, channel, step, code | bit);
                                changed = true;
                            }
                        }
                        dr += 1;
                    }
                } else {
                    var pr: i64 = 0;
                    while pr < clip_h {
                        let {idx: i64 = c * clip_h + pr, value: i64 = w.editor_clip_code[idx]};
                        if value != NOTE_REST {
                            set_note(score, channel, step, value);
                            set_note_length(score, channel, step, w.editor_clip_len[idx]);
                            set_note_fx_raw(score, channel, step, w.editor_clip_fx[idx]);
                            set_note_wave_raw(score, channel, step, w.editor_clip_wave[idx]);
                            changed = true;
                        }
                        pr += 1;
                    }
                }
            }
        }
        c += 1;
    }
    changed
}

fn reset_note_fx(score: &mut i64[], channel: i64, step: i64) {
    set_note_fx_raw(score, channel, step, NOTE_FX_INHERIT);
}

fn score_bpm(score: &i64[]) -> i64 {
    let step_us: i64 = (*score)[SCORE_STEP_US];
    if step_us <= 0 {
        ret 120
    }
    let unit: i64 = step_us * 4;
    (60000000 + unit / 2) / unit
}

fn set_bpm(score: &mut i64[], bpm: i64) {
    var next: i64 = bpm;
    if next < EDITOR_MIN_BPM {
        next = EDITOR_MIN_BPM
    }
    if next > EDITOR_MAX_BPM {
        next = EDITOR_MAX_BPM
    }
    var step_us: i64 = 60000000 / (next * 4);
    if step_us < 1 {
        step_us = 1
    }
    (*score)[SCORE_STEP_US] = step_us;
}

fn toggle_cell(score: &mut i64[], channel: i64, step: i64, pitch: i64) -> bool {
    if !(is_pitched(channel)) {
        ret false
    }
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps {
        ret false
    }
    let current: i64 = note_at(score, channel, step);
    var next: i64 = pitch;
    if current == pitch {
        next = NOTE_REST
    }
    if current == NOTE_REST && next != NOTE_REST {
        set_note_length(score, channel, step, 1);
        set_note_fx_raw(score, channel, step, NOTE_FX_INHERIT);
        set_note_wave_raw(score, channel, step, NOTE_WAVE_INHERIT);
    }
    set_note(score, channel, step, next);
    true
}

fn toggle_drum_bit(score: &mut i64[], channel: i64, step: i64, row: i64) -> bool {
    if channel != CH_DRUMS {
        ret false
    }
    let {steps: i64 = (*score)[SCORE_STEPS], bit: i64 = drum_bit(row)};
    if step < 0 || step >= steps || bit == 0 {
        ret false
    }
    let current: i64 = note_at(score, channel, step);
    var next: i64 = current | bit;
    if current & bit != 0 {
        next = current & 0 - 1 - bit
    }
    if current == 0 || next == 0 {
        set_note_fx_raw(score, channel, step, NOTE_FX_INHERIT);
        set_note_wave_raw(score, channel, step, NOTE_WAVE_INHERIT);
    }
    set_note(score, channel, step, next);
    true
}

fn clear_section(score: &mut i64[], channel: i64, section: i64) {
    if section < 0 || section >= (*score)[SCORE_SECTIONS] {
        ret
    }
    let first: i64 = section * STEPS_PER_SECTION;
    var offset: i64 = 0;
    while offset < STEPS_PER_SECTION {
        let step: i64 = first + offset;
        if channel == CH_DRUMS {
            set_note(score, channel, step, 0);
        } else {
            set_note(score, channel, step, NOTE_REST);
            set_note_length(score, channel, step, 1);
        }
        set_note_fx_raw(score, channel, step, NOTE_FX_INHERIT);
        set_note_wave_raw(score, channel, step, NOTE_WAVE_INHERIT);
        offset += 1;
    }
}

// Append a new empty section (16 steps) to a score and keep the flat table
// layout valid. Returns false when the score is malformed or full.
fn score_section_count(score: &i64[]) -> i64 {
    let sections: i64 = (*score)[SCORE_SECTIONS];
    if sections > 0 { sections } else { 1 }
}

fn add_editor_section(score: &mut i64[]) -> bool {
    let {sections: i64 = (*score)[SCORE_SECTIONS], steps: i64 = (*score)[SCORE_STEPS]};
    if sections <= 0 || steps <= 0 || sections * STEPS_PER_SECTION != steps { ret false }
    if sections >= EDITOR_MAX_SECTIONS { ret false }
    let new_steps: i64 = steps + STEPS_PER_SECTION;
    let {
        masks_at: i64 = SCORE_HEADER,
        chords_at: i64 = masks_at + sections,
        thirds_at: i64 = chords_at + sections,
        notes_at: i64 = thirds_at + sections,
        lengths_at: i64 = notes_at + steps * CHANNEL_COUNT,
        fx_at: i64 = lengths_at + steps * CHANNEL_COUNT,
        waves_at: i64 = fx_at + steps * CHANNEL_COUNT,
        config_at: i64 = waves_at + steps * CHANNEL_COUNT,
        old_len: i64 = (*score).len()
    };
    if config_at + SCORE_CONFIG_SIZE > old_len { ret false }
    var built: i64[] = arr<i64>(EDITOR_SCORE_SIZE);
    if built == null { ret false }
    built.{
        push((*score)[SCORE_STEP_US]),
        push(new_steps),
        push(sections + 1),
        push((*score)[SCORE_FLAGS]),
    }
    var i: i64 = 0;
    while i < sections {
        built.push((*score)[masks_at + i]);
        i += 1;
    }
    built.push(EDITOR_FULL_MASK);
    i = 0;
    while i < sections {
        built.push((*score)[chords_at + i]);
        i += 1;
    }
    built.push(0);
    i = 0;
    while i < sections {
        built.push((*score)[thirds_at + i]);
        i += 1;
    }
    built.push(3);
    var {n: i64 = 0, ch: i64 = 0};
    while ch < CHANNEL_COUNT {
        let note_default: i64 = if ch == CH_DRUMS { 0 } else { NOTE_REST };
        i = 0;
        while i < steps {
            built.push((*score)[notes_at + ch * steps + i]);
            i += 1;
        }
        n = 0;
        while n < STEPS_PER_SECTION {
            built.push(note_default);
            n += 1;
        }
        ch += 1;
    }
    ch = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            built.push((*score)[lengths_at + ch * steps + i]);
            i += 1;
        }
        n = 0;
        while n < STEPS_PER_SECTION {
            built.push(1);
            n += 1;
        }
        ch += 1;
    }
    ch = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            built.push((*score)[fx_at + ch * steps + i]);
            i += 1;
        }
        n = 0;
        while n < STEPS_PER_SECTION {
            built.push(NOTE_FX_INHERIT);
            n += 1;
        }
        ch += 1;
    }
    ch = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            built.push((*score)[waves_at + ch * steps + i]);
            i += 1;
        }
        n = 0;
        while n < STEPS_PER_SECTION {
            built.push(NOTE_WAVE_INHERIT);
            n += 1;
        }
        ch += 1;
    }
    i = 0;
    while i < SCORE_CONFIG_SIZE {
        built.push((*score)[config_at + i]);
        i += 1;
    }
    score.clear();
    i = 0;
    while i < built.len() {
        score.push(built[i]);
        i += 1;
    }
    built.free();
    true
}

// Remove a section from the flat score table. The last section cannot be removed.
fn remove_editor_section(score: &mut i64[], index: i64) -> bool {
    let {sections: i64 = (*score)[SCORE_SECTIONS], steps: i64 = (*score)[SCORE_STEPS]};
    if sections <= 1 || steps <= 0 || sections * STEPS_PER_SECTION != steps { ret false }
    var remove_index: i64 = index;
    if remove_index < 0 { remove_index = 0 }
    if remove_index >= sections { remove_index = sections - 1 }
    let new_steps: i64 = steps - STEPS_PER_SECTION;
    let {
        masks_at: i64 = SCORE_HEADER,
        chords_at: i64 = masks_at + sections,
        thirds_at: i64 = chords_at + sections,
        notes_at: i64 = thirds_at + sections,
        lengths_at: i64 = notes_at + steps * CHANNEL_COUNT,
        fx_at: i64 = lengths_at + steps * CHANNEL_COUNT,
        waves_at: i64 = fx_at + steps * CHANNEL_COUNT,
        config_at: i64 = waves_at + steps * CHANNEL_COUNT,
        old_len: i64 = (*score).len()
    };
    if config_at + SCORE_CONFIG_SIZE > old_len { ret false }
    var built: i64[] = arr<i64>(EDITOR_SCORE_SIZE);
    if built == null { ret false }
    built.{
        push((*score)[SCORE_STEP_US]),
        push(new_steps),
        push(sections - 1),
        push((*score)[SCORE_FLAGS]),
    }
    var i: i64 = 0;
    while i < sections {
        if i != remove_index { built.push((*score)[masks_at + i]) }
        i += 1;
    }
    i = 0;
    while i < sections {
        if i != remove_index { built.push((*score)[chords_at + i]) }
        i += 1;
    }
    i = 0;
    while i < sections {
        if i != remove_index { built.push((*score)[thirds_at + i]) }
        i += 1;
    }
    let removed_first: i64 = remove_index * STEPS_PER_SECTION;
    var ch: i64 = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            if i < removed_first || i >= removed_first + STEPS_PER_SECTION {
                built.push((*score)[notes_at + ch * steps + i]);
            }
            i += 1;
        }
        ch += 1;
    }
    ch = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            if i < removed_first || i >= removed_first + STEPS_PER_SECTION {
                built.push((*score)[lengths_at + ch * steps + i]);
            }
            i += 1;
        }
        ch += 1;
    }
    ch = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            if i < removed_first || i >= removed_first + STEPS_PER_SECTION {
                built.push((*score)[fx_at + ch * steps + i]);
            }
            i += 1;
        }
        ch += 1;
    }
    ch = 0;
    while ch < CHANNEL_COUNT {
        i = 0;
        while i < steps {
            if i < removed_first || i >= removed_first + STEPS_PER_SECTION {
                built.push((*score)[waves_at + ch * steps + i]);
            }
            i += 1;
        }
        ch += 1;
    }
    i = 0;
    while i < SCORE_CONFIG_SIZE {
        built.push((*score)[config_at + i]);
        i += 1;
    }
    score.clear();
    i = 0;
    while i < built.len() {
        score.push(built[i]);
        i += 1;
    }
    built.free();
    true
}

fn pitch_label(pitch: i64) -> &str {
    match pitch {
        -48 => "A0",
        -36 => "A1",
        -24 => "A2",
        -12 => "A3",
        0 => "A4",
        12 => "A5",
        24 => "A6",
        36 => "A7",
        48 => "A8",
        60 => "A9",
        _ => "",
    }
}

fn pitch_letter(step: i64) -> &str {
    match step {
        0 => "A",
        1 => "A#",
        2 => "B",
        3 => "C",
        4 => "C#",
        5 => "D",
        6 => "D#",
        7 => "E",
        8 => "F",
        9 => "F#",
        10 => "G",
        _ => "G#",
    }
}

fn pitch_octave(pitch: i64) -> i64 {
    var {octave: i64 = 4, value: i64 = pitch};
    while value < 0 {
        value += 12;
        octave -= 1;
    }
    while value >= 12 {
        value -= 12;
        octave += 1;
    }
    octave
}

fn pitch_semitone(pitch: i64) -> i64 {
    var value: i64 = pitch;
    while value < 0 {
        value += 12;
    }
    while value >= 12 {
        value -= 12;
    }
    value
}

fn min_i64(a: i64, b: i64) -> i64 {
    if a < b { ret a }
    b
}

fn max_i64(a: i64, b: i64) -> i64 {
    if a > b { ret a }
    b
}

fn clamp_pitch_row(row: i64) -> i64 {
    if row < 0 { ret 0 }
    if row >= EDITOR_ROWS { ret EDITOR_ROWS - 1 }
    row
}

fn sel_col_lo(w: &World) -> i64 {
    min_i64(w.editor_sel_col0, w.editor_sel_col1)
}
fn sel_col_hi(w: &World) -> i64 {
    max_i64(w.editor_sel_col0, w.editor_sel_col1)
}
fn sel_row_lo(w: &World) -> i64 {
    min_i64(w.editor_sel_row0, w.editor_sel_row1)
}
fn sel_row_hi(w: &World) -> i64 {
    max_i64(w.editor_sel_row0, w.editor_sel_row1)
}

fn sel_idx(col: i64, row: i64) -> i64 {
    col * EDITOR_ROWS + row
}

fn clear_selection(w: &mut World) {
    var index: i64 = 0;
    while index < EDITOR_SEL_CELLS {
        w.editor_sel_cells[index] = false;
        index += 1;
    }
    w.editor_sel_on = false;
    w.editor_sel_dragging = false;
}

fn selection_any(w: &World) -> bool {
    var index: i64 = 0;
    while index < EDITOR_SEL_CELLS {
        if w.editor_sel_cells[index] { ret true }
        index += 1;
    }
    false
}

fn cell_selected(w: &World, col: i64, row: i64) -> bool {
    if col < 0 || col >= 16 || row < 0 || row >= EDITOR_ROWS { ret false }
    w.editor_sel_cells[sel_idx(col, row)]
}

fn select_cell(w: &mut World, col: i64, row: i64) {
    if col < 0 || col >= 16 || row < 0 || row >= EDITOR_ROWS { ret }
    w.editor_sel_cells[sel_idx(col, row)] = true;
    w.editor_sel_on = true;
}

fn toggle_select_cell(w: &mut World, col: i64, row: i64) {
    if col < 0 || col >= 16 || row < 0 || row >= EDITOR_ROWS { ret }
    let idx: i64 = sel_idx(col, row);
    w.editor_sel_cells[idx] = !w.editor_sel_cells[idx];
    w.editor_sel_on = selection_any(w);
}

fn cell_has_note(w: &World, score: &i64[], channel: i64, col: i64, row: i64) -> bool {
    let {
        step: i64 = w.editor_section * STEPS_PER_SECTION + col,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        if row < 0 || row >= EDITOR_DRUM_ROWS { ret false }
        ret note_at(score, channel, step) & drum_bit(row) != 0;
    }
    if row < 0 || row >= EDITOR_ROWS { ret false }
    note_at(score, channel, step) == EDITOR_HIGH_PITCH - row
}

fn cursor_cell_has_note(w: &World, score: &i64[], channel: i64) -> bool {
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        step: i64 = section_first + w.editor_col
    };
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        let code: i64 = note_at(score, channel, step);
        ret code & drum_bit(w.editor_row) != 0;
    }
    note_at(score, channel, step) == EDITOR_HIGH_PITCH - w.editor_row
}

fn note_selected_at(w: &World, score: &i64[], channel: i64, col: i64, row: i64) -> bool {
    if !(cell_selected(w, col, row)) { ret false }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        step: i64 = section_first + col
    };
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        if row < 0 || row >= EDITOR_DRUM_ROWS { ret false }
        let code: i64 = note_at(score, channel, step);
        ret code & drum_bit(row) != 0;
    }
    let value: i64 = note_at(score, channel, step);
    if value == NOTE_REST { ret false }
    EDITOR_HIGH_PITCH - value == row
}

fn selected_step_has_note(w: &World, score: &i64[], channel: i64, col: i64) -> bool {
    if !(selection_any(w)) { ret false }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        step: i64 = section_first + col
    };
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        let code: i64 = note_at(score, channel, step);
        var row: i64 = 0;
        while row < EDITOR_DRUM_ROWS {
            if cell_selected(w, col, row) && code & drum_bit(row) != 0 { ret true }
            row += 1;
        }
        ret false;
    }
    let value: i64 = note_at(score, channel, step);
    if value == NOTE_REST { ret false }
    let note_row: i64 = EDITOR_HIGH_PITCH - value;
    note_selected_at(w, score, channel, col, note_row)
}

fn selection_note_count(w: &World, score: &i64[], channel: i64) -> i64 {
    if !(selection_any(w)) { ret 0 }
    var {count: i64 = 0, col: i64 = 0};
    while col < 16 {
        if channel == CH_DRUMS {
            var row: i64 = 0;
            while row < EDITOR_DRUM_ROWS {
                if note_selected_at(w, score, channel, col, row) {
                    count += 1
                }
                row += 1;
            }
        } else if selected_step_has_note(w, score, channel, col) {
            count += 1
        }
        col += 1;
    }
    count
}

fn target_has_notes(w: &World, score: &i64[], channel: i64) -> bool {
    if selection_any(w) {
        ret selection_note_count(w, score, channel) > 0
    }
    cursor_cell_has_note(w, score, channel)
}

fn target_fx_state(score: &i64[], w: &World, channel: i64, bit: i64) -> i64 {
    if selection_any(w) {
        var {total: i64 = 0, with: i64 = 0, col: i64 = 0};
        while col < 16 {
            if selected_step_has_note(w, score, channel, col) {
                total += 1;
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                if note_fx_effective(score, channel, step) & bit != 0 {
                    with += 1
                }
            }
            col += 1;
        }
        if total == 0 { ret 0 }
        if with == total { ret 2 }
        if with > 0 { ret 1 }
        ret 0;
    }
    if cursor_cell_has_note(w, score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        if note_fx_effective(score, channel, cursor_step) & bit != 0 { ret 2 }
    }
    0
}

fn target_fx_default_all(score: &i64[], w: &World, channel: i64) -> bool {
    if selection_any(w) {
        var {total: i64 = 0, all_default: bool = true, col: i64 = 0};
        while col < 16 {
            if selected_step_has_note(w, score, channel, col) {
                total += 1;
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                if note_fx_custom(score, channel, step) {
                    all_default = false
                }
            }
            col += 1;
        }
        if total == 0 { ret false }
        ret all_default;
    }
    if cursor_cell_has_note(w, score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        ret !(note_fx_custom(score, channel, cursor_step));
    }
    false
}

// Select every note visible in the current 16-step section (Ctrl+A).
fn select_all_visible(w: &mut World, score: &i64[], channel: i64) {
    var index: i64 = 0;
    while index < EDITOR_SEL_CELLS {
        w.editor_sel_cells[index] = false;
        index += 1;
    }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var col: i64 = 0;
    while col < 16 {
        let step: i64 = section_first + col;
        if step >= 0 && step < steps {
            if channel == CH_DRUMS {
                let code: i64 = note_at(score, channel, step);
                var row: i64 = 0;
                while row < EDITOR_DRUM_ROWS {
                    if code & drum_bit(row) != 0 {
                        w.editor_sel_cells[sel_idx(col, row)] = true
                    }
                    row += 1;
                }
            } else {
                let value: i64 = note_at(score, channel, step);
                if value != NOTE_REST {
                    let note_row: i64 = EDITOR_HIGH_PITCH - value;
                    if note_row >= 0 && note_row < EDITOR_ROWS {
                        w.editor_sel_cells[sel_idx(col, note_row)] = true
                    }
                }
            }
        }
        col += 1;
    }
    w.editor_sel_on = selection_any(w);
    w.editor_sel_dragging = false;
}

fn select_drag_rectangle(w: &mut World, score: &i64[], channel: i64, additive: bool) {
    var {index: i64 = 0, existing: bool[] = arr<bool>(0)};
    if additive && w.editor_sel_on {
        while index < EDITOR_SEL_CELLS {
            let _ = existing.push(w.editor_sel_cells[index]);
            index += 1;
        }
    }
    index = 0;
    while index < EDITOR_SEL_CELLS {
        w.editor_sel_cells[index] = false;
        index += 1;
    }
    if additive && existing.len() == EDITOR_SEL_CELLS {
        index = 0;
        while index < EDITOR_SEL_CELLS {
            w.editor_sel_cells[index] = existing[index];
            index += 1;
        }
    }
    existing.free();
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    let {
        col_a: i64 = max_i64(0, sel_col_lo(w)),
        col_b: i64 = min_i64(15, sel_col_hi(w)),
        row_a: i64 = max_i64(0, sel_row_lo(w)),
        row_b: i64 = if channel == CH_DRUMS { min_i64(EDITOR_DRUM_ROWS - 1, sel_row_hi(w)) } else { min_i64(EDITOR_ROWS - 1, sel_row_hi(w)) }
    };
    var col: i64 = col_a;
    while col <= col_b {
        let step: i64 = section_first + col;
        if step >= 0 && step < steps {
            if channel == CH_DRUMS {
                let code: i64 = note_at(score, channel, step);
                var row: i64 = row_a;
                while row <= row_b {
                    if code & drum_bit(row) != 0 {
                        w.editor_sel_cells[sel_idx(col, row)] = true
                    }
                    row += 1;
                }
            } else {
                let value: i64 = note_at(score, channel, step);
                if value != NOTE_REST {
                    let note_row: i64 = EDITOR_HIGH_PITCH - value;
                    if note_row >= row_a && note_row <= row_b {
                        w.editor_sel_cells[sel_idx(col, note_row)] = true
                    }
                }
            }
        }
        col += 1;
    }
    w.editor_sel_on = selection_any(w);
}

fn ensure_row_visible(w: &mut World) {
    if w.editor_layer == CH_DRUMS { ret }
    if w.editor_row < w.editor_scroll {
        w.editor_scroll = w.editor_row
    }
    if w.editor_row >= w.editor_scroll + EDITOR_VISIBLE_ROWS {
        w.editor_scroll = w.editor_row - EDITOR_VISIBLE_ROWS + 1
    }
    if w.editor_scroll < 0 {
        w.editor_scroll = 0
    }
    if w.editor_scroll > EDITOR_ROWS - EDITOR_VISIBLE_ROWS {
        w.editor_scroll = EDITOR_ROWS - EDITOR_VISIBLE_ROWS
    }
}

fn set_step_fx_bit(score: &mut i64[], channel: i64, step: i64, bit: i64, on: bool) {
    let {raw: i64 = note_fx_raw(score, channel, step), ch_fx: i64 = channel_fx(score, channel)};
    var mask: i64 = if raw > NOTE_FX_INHERIT { raw - 1 } else { ch_fx };
    if on {
        mask |= bit
    } else {
        mask &= 0 - 1 - bit
    }
    let stored: i64 = if mask == ch_fx { NOTE_FX_INHERIT } else { mask + 1 };
    set_note_fx_raw(score, channel, step, stored);
}

fn drum_hits_label(code: i64) -> &str {
    match code {
        0 => "NONE",
        1 => "KICK",
        2 => "SNARE",
        3 => "KICK+SNARE",
        4 => "HAT",
        5 => "KICK+HAT",
        6 => "SNARE+HAT",
        _ => "ALL",
    }
}

type ChipBox {
    pub { x: i64, y: i64, width: i64, height: i64 },
}

fn make_box(x: i64, y: i64, width: i64, height: i64) -> ChipBox {
    ret ChipBox { x: x, y: y, width: width, height: height };
}

fn draw_icon(app: &mut App, x: i64, y: i64, icon: i64, color: u32) {
    if icon == ICON_START {
        app.fill_rect(x, y, 2, 7, color);
        var row: i64 = 0;
        while row < 7 {
            let inset_start: i64 = if row < 3 { 3 - row } else { row - 3 };
            app.fill_rect(x + 2 + inset_start, y + row, 5 - inset_start, 1, color);
            row += 1;
        }
        ret;
    }
    if icon == ICON_PLAY {
        var prow: i64 = 0;
        while prow < 7 {
            let inset_play: i64 = if prow < 3 { 3 - prow } else { prow - 3 };
            app.fill_rect(x + 1, y + prow, 5 - inset_play, 1, color);
            prow += 1;
        }
        ret;
    }
    if icon == ICON_STOP {
        app.fill_rect(x + 1, y, 5, 7, color);
        ret;
    }
    if icon == ICON_UNDO {
        app.{
            line(x + 1, y + 2, x + 3, y + 1, color),
            line(x + 1, y + 2, x + 3, y + 3, color),
            line(x + 3, y + 1, x + 5, y + 1, color),
            line(x + 5, y + 1, x + 6, y + 3, color),
            line(x + 6, y + 3, x + 5, y + 5, color),
            line(x + 5, y + 5, x + 2, y + 5, color),
        }
        ret;
    }
    if icon == ICON_REDO {
        app.{
            line(x + 6, y + 2, x + 4, y + 1, color),
            line(x + 6, y + 2, x + 4, y + 3, color),
            line(x + 4, y + 1, x + 2, y + 1, color),
            line(x + 2, y + 1, x + 1, y + 3, color),
            line(x + 1, y + 3, x + 2, y + 5, color),
            line(x + 2, y + 5, x + 5, y + 5, color),
        }
        ret;
    }
    if icon == ICON_MUTE || icon == ICON_UNMUTE {
        app.fill_rect(x, y + 2, 2, 3, color);
        var srow: i64 = 0;
        while srow < 7 {
            let inset_spk: i64 = if srow < 3 { 3 - srow } else { srow - 3 };
            app.fill_rect(x + 2 + inset_spk, y + srow, 4 - inset_spk, 1, color);
            srow += 1;
        }
        if icon == ICON_MUTE {
            app.line(x + 1, y + 6, x + 6, y + 0, color);
        } else {
            app.line(x + 6, y + 1, x + 6, y + 5, color);
        }
        ret;
    }
    if icon == ICON_CLEAR {
        app.{
            fill_rect(x + 1, y + 1, 5, 1, color),
            fill_rect(x + 3, y, 1, 1, color),
            line(x + 2, y + 2, x + 2, y + 5, color),
            line(x + 4, y + 2, x + 4, y + 5, color),
            line(x + 2, y + 5, x + 4, y + 5, color),
        }
        ret;
    }
    if icon == ICON_UP {
        app.{
            fill_rect(x + 3, y, 1, 1, color),
            fill_rect(x + 2, y + 1, 3, 1, color),
            fill_rect(x + 1, y + 2, 5, 1, color),
            fill_rect(x + 3, y + 2, 1, 5, color),
        }
        ret;
    }
    if icon == ICON_DOWN {
        app.{
            fill_rect(x + 3, y, 1, 5, color),
            fill_rect(x + 1, y + 4, 5, 1, color),
            fill_rect(x + 2, y + 5, 3, 1, color),
            fill_rect(x + 3, y + 6, 1, 1, color),
        }
        ret;
    }
    if icon == ICON_DEL {
        app.{
            line(x + 1, y + 1, x + 5, y + 5, color),
            line(x + 5, y + 1, x + 1, y + 5, color),
        }
        ret;
    }
    if icon == ICON_COPY {
        app.{
            rect(x, y, 4, 5, color),
            rect(x + 2, y + 2, 4, 5, color),
        }
        ret;
    }
    if icon == ICON_CUT {
        app.{
            circle(x + 2, y + 1, 1, color),
            circle(x + 2, y + 5, 1, color),
            line(x + 3, y + 2, x + 6, y + 5, color),
            line(x + 3, y + 4, x + 6, y + 1, color),
        }
        ret;
    }
    app.{
        rect(x + 1, y, 5, 7, color),
        fill_rect(x + 2, y + 2, 3, 4, color),
    }
}

fn fx_badge_row(kind: i64, row: i64) -> i64 {
    match kind {
        0 => match row { 0 => 15, 1 => 15, 2 => 6, 3 => 6, _ => 0 }, // PLK pick
        1 => match row { 0 => 1, 1 => 3, 2 => 5, 3 => 9, _ => 0 }, // BND bend
        2 => match row { 0 => 0, 1 => 4, 2 => 10, 3 => 5, _ => 0 }, // VIB wave
        3 => match row { 0 => 9, 1 => 9, 2 => 9, 3 => 9, _ => 6 }, // UNI U
        4 => match row { 0 => 6, 1 => 9, 2 => 9, 3 => 9, _ => 6 }, // PHA ring
        _ => match row { 0 => 0, 1 => 15, 2 => 0, 3 => 15, _ => 0 }, // DEF dash
    }
}

fn draw_fx_badge(app: &mut App, x: i64, y: i64, kind: i64, ink: u32) {
    var row: i64 = 0;
    while row < 5 {
        let bits: i64 = fx_badge_row(kind, row);
        var col: i64 = 0;
        while col < 4 {
            if bits & 1 << 3 - col != 0 {
                app.fill_rect(x + col, y + row, 1, 1, ink);
            }
            col += 1;
        }
        row += 1;
    }
}

fn draw_note_marks(app: &mut App, score: &i64[], channel: i64, step: i64, cell_y: i64) {
    let {
        ink: u32 = rgb(18, 12, 32),
        cell_x: i64 = EDITOR_GRID_X + step % STEPS_PER_SECTION * EDITOR_CELL_W,
        cell_w: i64 = EDITOR_CELL_W,
        cell_h: i64 = if channel == CH_DRUMS { EDITOR_DRUM_CELL_H } else { EDITOR_CELL_H }
    };
    if note_wave_raw(score, channel, step) > NOTE_WAVE_INHERIT {
        app.{
            text_size(1),
            text(cell_x + 1, cell_y + (cell_h - 7) / 2, wave_name(note_wave_effective(score, channel, step)), ink),
        }
    }
    let fx_mask: i64 = note_fx_effective(score, channel, step);
    var {badge_count: i64 = 0, index: i64 = 0};
    while index < EDITOR_EFFECTS {
        if fx_mask & effect_bit(index) != 0 { badge_count += 1 }
        index += 1;
    }
    var show_def: bool = false;
    if badge_count == 0 {
        badge_count = 1;
        show_def = true;
    }
    let {
        total_w: i64 = badge_count * 5 - 1,
        start_x: i64 = cell_x + cell_w - 1 - total_w,
        icon_y: i64 = cell_y + (cell_h - 5) / 2
    };
    if show_def {
        draw_fx_badge(app, start_x, icon_y, 5, ink);
        ret;
    }
    var {slot: i64 = 0, effect: i64 = 0};
    while effect < EDITOR_EFFECTS {
        if fx_mask & effect_bit(effect) != 0 {
            draw_fx_badge(app, start_x + slot * 5, icon_y, effect, ink);
            slot += 1;
        }
        effect += 1;
    }
}

fn help_header(app: &mut App, y: i64, label: &str, color: u32) {
    app.{
        text_size(1),
        text(44, y, label, color),
    }
}

fn help_row(app: &mut App, y: i64, key: &str, description: &str) {
    app.{
        text_size(1),
        text(44, y, key, rgb(255, 190, 220)),
        text(238, y, description, rgb(210, 195, 215)),
    }
}

fn draw_music_help(app: &mut App, w: &mut World, color: u32) {
    app.{
        fill_rect(0, 0, WIDTH, HEIGHT, rgb(7, 10, 24)),
        text_size(2),
        text(44, 24, "MUSIC EDITOR HELP", rgb(255, 228, 236)),
    }
    if draw_chip_icon(app, make_box(820, 20, 96, 28), ICON_DEL, "CLOSE", color) {
        w.editor_help = false;
        audio::sfx(app, audio::UI_BACK);
    }
    help_header(app, 62, "TRANSPORT", color);
    help_row(app, 76, "START", "Jump the playhead to the beginning");
    help_row(app, 90, "PLAY / STOP", "Play from cursor or stop playback");
    help_row(app, 104, "BPM - / +", "Change the tempo of the current track");
    help_row(app, 118, "UNDO / REDO", "Undo or redo edits");
    help_row(app, 132, "MUTE / UNMUTE", "Disable or enable the selected channel");
    help_row(app, 146, "CLEAR", "Clear the selected channel in this section");
    help_row(app, 160, "SAVE", "Save all three tracks to the song file");
    help_row(app, 174, "HELP", "Open or close this help screen");
    help_header(app, 196, "TRACKS, CHANNELS AND SECTIONS", color);
    help_row(app, 210, "MENU / COMBAT / BOSS", "Select a track (keys 1 / 2 / 3)");
    help_row(app, 224, "CHANNEL BUTTONS", "Select a channel (key V); double-click to solo");
    help_row(app,
        238,
        "<  >  NUMBER BUTTONS  +  -",
        "Select a section; + adds and - removes (Ctrl+Left / Right)");
    help_header(app, 260, "GRID AND NOTES", color);
    help_row(app, 274, "CLICK / DRAG", "Move the cursor or select notes");
    help_row(app, 288, "CTRL+CLICK", "Add or remove a note from the selection");
    help_row(app, 302, "ARROWS", "Move the cursor; Shift+arrows move by 4 steps");
    help_row(app, 316, "ENTER", "Toggle a note or drum hit at the cursor");
    help_row(app, 330, "DELETE", "Delete the cursor note or selected notes");
    help_row(app, 344, "CTRL+A / CTRL+D", "Select all visible notes or deselect all");
    help_row(app, 358, "CTRL+UP / DOWN", "Move selected notes up or down");
    help_row(app, 372, "CTRL+C / X / V", "Copy, cut and paste selected notes");
    help_row(app, 386, "SPACE", "Play from the cursor; press again to stop");
    help_row(app, 400, "E / P  OR  LEN - / +", "Shorten or lengthen a note");
    help_header(app, 422, "INSTRUMENTS, FX AND SELECTION", color);
    help_row(app, 436, "INST BUTTONS", "Channel wave; for drums, wave of the selected drum row");
    help_row(app, 450, "FX BUTTONS", "Default effects for the selected channel");
    help_row(app, 464, "NOTE INST", "Per-note wave override; click again to inherit");
    help_row(app, 478, "NOTE FX / DEF", "Per-note effects; DEF returns to the channel default");
    help_row(app, 492, "SEL BUTTONS", "Move, delete, copy, cut or paste selected notes");
    help_row(app, 506, "ICONS IN A NOTE", "Wave type and active FX: PLK BND VIB UNI PHA, or DEF");
    app.{
        text_size(1),
        text_centered(WIDTH / 2, HEIGHT - 20, "ESC OR CLOSE RETURNS TO THE MUSIC EDITOR", rgb(170, 140, 170)),
    }
}

fn draw_chip(app: &mut App, box: ChipBox, label: &str, active: bool, color: u32) -> bool {
    draw_chip_state(app, box, label, if active { 2 } else { 0 }, color)
}

fn draw_chip_icon(app: &mut App, box: ChipBox, icon_state: i64, label: &str, color: u32) -> bool {
    let {
        x: i64 = box.x,
        y: i64 = box.y,
        width: i64 = box.width,
        height: i64 = box.height,
        icon: i64 = icon_state % 16,
        state: i64 = icon_state / 16
    };
    let hot: bool = app.hovered(x, y, width, height);
    var {face: u32 = rgb(16, 24, 44), edge: u32 = rgb(62, 84, 122)};
    if state == 2 {
        face = mix(color, rgb(8, 10, 18), 0.45);
        edge = color;
    } else if state == 1 {
        face = mix(color, rgb(230, 240, 250), 0.45);
        edge = mix(color, rgb(255, 255, 255), 0.65);
    } else if hot {
        face = rgb(30, 46, 78);
        edge = rgb(180, 220, 240);
    }
    app.{
        fill_rect(x, y, width, height, face),
        rect(x, y, width, height, edge),
    }
    let {
        text_color: u32 = if state > 0 { rgb(240, 250, 255) } else { rgb(230, 200, 216) },
        total_width: i64 = 7 + 3 + text_width(label, 1),
        start_x: i64 = x + (width - total_width) / 2
    };
    draw_icon(app, start_x, y + height / 2 - 3, icon, text_color);
    app.{
        text_size(1),
        text(start_x + 10, y + height / 2 - 4, label, text_color),
    }
    hot && app.input.clicked
}

fn draw_chip_state(app: &mut App, box: ChipBox, label: &str, state: i64, color: u32) -> bool {
    let {x: i64 = box.x, y: i64 = box.y, width: i64 = box.width, height: i64 = box.height};
    let hot: bool = app.hovered(x, y, width, height);
    var {face: u32 = rgb(16, 24, 44), edge: u32 = rgb(62, 84, 122)};
    if state == 2 {
        face = mix(color, rgb(8, 10, 18), 0.45);
        edge = color;
    } else if state == 1 {
        face = mix(color, rgb(230, 240, 250), 0.45);
        edge = mix(color, rgb(255, 255, 255), 0.65);
    } else if hot {
        face = rgb(30, 46, 78);
        edge = rgb(180, 220, 240);
    }
    app.{
        fill_rect(x, y, width, height, face),
        rect(x, y, width, height, edge),
        text_size(1),
    }
    app.text_centered(x + width / 2,
        y + height / 2 - 4,
        label,
        if state > 0 { rgb(240, 250, 255) } else { rgb(230, 200, 216) });
    hot && app.input.clicked
}

fn adjust_note_length(score: &mut i64[], channel: i64, step: i64, delta: i64) -> bool {
    let steps: i64 = (*score)[SCORE_STEPS];
    if !(is_pitched(channel)) || step < 0 || step >= steps {
        ret false
    }
    if note_at(score, channel, step) == NOTE_REST {
        ret false
    }
    let {current: i64 = note_length(score, channel, step), next: i64 = current + delta};
    if next < 1 || next > MAX_NOTE_LEN {
        ret false
    }
    set_note_length(score, channel, step, next);
    true
}

fn draw_pitch_grid(app: &mut App, w: &World, score: &i64[], channel: i64, color: u32) {
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var first_row: i64 = w.editor_scroll;
    if first_row < 0 { first_row = 0 }
    if first_row > EDITOR_ROWS - EDITOR_VISIBLE_ROWS {
        first_row = EDITOR_ROWS - EDITOR_VISIBLE_ROWS
    }
    var visible_row: i64 = 0;
    while visible_row < EDITOR_VISIBLE_ROWS {
        let {
            grid_row: i64 = first_row + visible_row,
            row_pitch: i64 = EDITOR_HIGH_PITCH - grid_row,
            octave_mark: bool = row_pitch % 12 == 0,
            row_y: i64 = EDITOR_GRID_Y + visible_row * EDITOR_CELL_H,
            band_color: u32 = if octave_mark { rgb(28, 20, 32) } else if grid_row % 2 == 0 { rgb(18, 13, 22) } else { rgb(14, 10, 18) }
        };
        app.fill_rect(EDITOR_GRID_X, row_y, EDITOR_CELL_W * 16, EDITOR_CELL_H - 1, band_color);
        if octave_mark {
            app.{
                text_size(1),
                text(EDITOR_GRID_X - 30, row_y, pitch_label(row_pitch), rgb(160, 160, 190)),
            }
        }
        var grid_col: i64 = 0;
        while grid_col < 16 {
            let {
                cell_step: i64 = section_first + grid_col,
                has_step: bool = cell_step < steps,
                cell_value: i64 = if has_step { note_at(score, channel, cell_step) } else { NOTE_REST },
                cell_x: i64 = EDITOR_GRID_X + grid_col * EDITOR_CELL_W,
                cell_hot: bool = has_step && app.hovered(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H),
                cursor_here: bool = w.editor_grid_focus && w.editor_col == grid_col && w.editor_row == grid_row,
                selected_here: bool = has_step && cell_value == row_pitch && w.editor_sel_on && cell_selected(w, grid_col, grid_row)
            };
            if has_step && cell_value == row_pitch {
                app.fill_rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, color);
                var held: i64 = note_length(score, channel, cell_step);
                if held > 16 - grid_col {
                    held = 16 - grid_col
                }
                app.fill_rect(cell_x,
                    row_y + EDITOR_CELL_H - 3,
                    held * EDITOR_CELL_W,
                    2,
                    mix(color, rgb(255, 250, 255), 0.55));
                draw_note_marks(app, score, channel, cell_step, row_y);
                if selected_here {
                    app.{
                        rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, rgb(255, 255, 255)),
                        fill_rect(cell_x + 1, row_y + 1, EDITOR_CELL_W - 2, 1, rgb(255, 255, 255)),
                    }
                }
            } else if cell_hot {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, rgb(220, 180, 210));
            }
            if cursor_here {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, rgb(230, 250, 252));
            }
            if grid_col % 4 == 0 {
                app.fill_rect(cell_x, row_y, 1, EDITOR_CELL_H - 1, rgb(110, 70, 90));
            }
            grid_col += 1;
        }
        visible_row += 1;
    }
    // White box only while dragging a new selection.
    if w.editor_sel_dragging {
        var {row_a: i64 = sel_row_lo(w), row_b: i64 = sel_row_hi(w)};
        if row_a < first_row { row_a = first_row }
        if row_b >= first_row + EDITOR_VISIBLE_ROWS { row_b = first_row + EDITOR_VISIBLE_ROWS - 1 }
        if row_b >= row_a {
            let {
                x0: i64 = EDITOR_GRID_X + sel_col_lo(w) * EDITOR_CELL_W,
                y0: i64 = EDITOR_GRID_Y + (row_a - first_row) * EDITOR_CELL_H,
                rw: i64 = (sel_col_hi(w) - (sel_col_lo(w) + 1)) * EDITOR_CELL_W,
                rh: i64 = (row_b - row_a + 1) * EDITOR_CELL_H
            };
            app.rect(x0, y0, rw, rh, rgb(255, 255, 255));
        }
    }
    // Vertical scrollbar (click and drag handled in the editor body).
    let {
        sb_x: i64 = EDITOR_SB_X,
        sb_y: i64 = EDITOR_GRID_Y,
        sb_h: i64 = EDITOR_VISIBLE_ROWS * EDITOR_CELL_H,
        thumb_h: i64 = max_i64(18, sb_h * EDITOR_VISIBLE_ROWS / EDITOR_ROWS),
        thumb_y: i64 = sb_y + (sb_h - thumb_h) * first_row / (EDITOR_ROWS - EDITOR_VISIBLE_ROWS),
        thumb_hot: bool = app.hovered(sb_x - 4, sb_y, EDITOR_SB_W + 8, sb_h)
    };
    app.{
        fill_rect(sb_x, sb_y, EDITOR_SB_W, sb_h, rgb(56, 30, 44)),
        fill_rect(sb_x, thumb_y, EDITOR_SB_W, thumb_h, if w.editor_scroll_drag || thumb_hot { rgb(250, 255, 240) } else { rgb(210, 190, 160) }),
    }
}

fn draw_drum_grid(app: &mut App, w: &mut World, score: &mut i64[], channel: i64, color: u32) {
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var row: i64 = 0;
    while row < EDITOR_DRUM_ROWS {
        let {
            bit: i64 = drum_bit(row),
            row_y: i64 = EDITOR_GRID_Y + row * EDITOR_DRUM_H,
            band_color: u32 = if row % 2 == 0 { rgb(22, 15, 26) } else { rgb(17, 11, 20) }
        };
        app.fill_rect(EDITOR_GRID_X, row_y, EDITOR_CELL_W * 16, EDITOR_DRUM_CELL_H, band_color);
        app.{
            text_size(1),
            text(44, row_y + 16, drum_name(row), rgb(210, 180, 210)),
        }
        var col: i64 = 0;
        while col < 16 {
            let {
                cell_step: i64 = section_first + col,
                has_step: bool = cell_step < steps,
                code: i64 = if has_step { note_at(score, channel, cell_step) } else { 0 },
                cell_x: i64 = EDITOR_GRID_X + col * EDITOR_CELL_W,
                active: bool = has_step && code & bit != 0,
                cell_hot: bool = has_step && app.hovered(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_CELL_H),
                cursor_here: bool = w.editor_grid_focus && w.editor_col == col && w.editor_row == row,
                selected_here: bool = active && w.editor_sel_on && cell_selected(w, col, row)
            };
            if active {
                app.fill_rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_CELL_H, color);
                draw_note_marks(app, score, channel, cell_step, row_y);
                if selected_here {
                    app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_CELL_H, rgb(255, 255, 255));
                }
            } else if cell_hot {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_CELL_H, rgb(220, 180, 210));
            }
            if cursor_here {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_CELL_H, rgb(230, 250, 252));
            }
            if col % 4 == 0 {
                app.fill_rect(cell_x, row_y, 1, EDITOR_DRUM_CELL_H - 2, rgb(110, 70, 90));
            }
            col += 1;
        }
        row += 1;
    }
    if w.editor_sel_dragging {
        let {
            x0: i64 = EDITOR_GRID_X + sel_col_lo(w) * EDITOR_CELL_W,
            y0: i64 = EDITOR_GRID_Y + sel_row_lo(w) * EDITOR_DRUM_H,
            rw: i64 = (sel_col_hi(w) - (sel_col_lo(w) + 1)) * EDITOR_CELL_W,
            rh: i64 = (sel_row_hi(w) - sel_row_lo(w)) * EDITOR_DRUM_H + EDITOR_DRUM_CELL_H
        };
        app.rect(x0, y0, rw, rh, rgb(255, 255, 255));
    }
}

fn solo_channel(w: &mut World, score: &mut i64[], channel: i64) {
    if w.editor_solo_active {
        if w.editor_solo_channel == channel {
            // Second double click: restore every channel to its pre-solo state.
            var ch: i64 = 0;
            while ch < EDITOR_CHANNELS {
                let bit: i64 = 1 << ch;
                if w.editor_saved_enabled_mask & bit != 0 {
                    set_channel_enabled(score, ch, true);
                } else {
                    set_channel_enabled(score, ch, false);
                }
                ch += 1;
            }
            w.editor_solo_active = false;
            w.editor_solo_channel = -1;
            ret;
        }
        // Switching solo to another channel keeps the original saved mask.
        var ch_switch: i64 = 0;
        while ch_switch < EDITOR_CHANNELS {
            set_channel_enabled(score, ch_switch, ch_switch == channel);
            ch_switch += 1;
        }
        w.editor_solo_channel = channel;
        ret;
    }
    var {mask: i64 = 0, ch2: i64 = 0};
    while ch2 < EDITOR_CHANNELS {
        if channel_enabled(score, ch2) {
            mask |= 1 << ch2
        }
        ch2 += 1;
    }
    w.editor_saved_enabled_mask = mask;
    var ch3: i64 = 0;
    while ch3 < EDITOR_CHANNELS {
        set_channel_enabled(score, ch3, ch3 == channel);
        ch3 += 1;
    }
    w.editor_solo_active = true;
    w.editor_solo_channel = channel;
}

fn channel_step_has_note(score: &i64[], channel: i64, step: i64) -> bool {
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        ret note_at(score, channel, step) != 0
    }
    note_at(score, channel, step) != NOTE_REST
}

fn channel_usage_count(score: &i64[], channel: i64, section: i64) -> i64 {
    let first: i64 = section * STEPS_PER_SECTION;
    var {count: i64 = 0, offset: i64 = 0};
    while offset < STEPS_PER_SECTION {
        if channel_step_has_note(score, channel, first + offset) {
            count += 1
        }
        offset += 1;
    }
    count
}

fn draw_music_editor_body(app: &mut App, w: &mut World, score: &mut i64[]) {
    let {
        track_color_now: u32 = track_color(w.editor_track),
        channel: i64 = w.editor_layer,
        channel_color_now: u32 = channel_color(channel),
        steps: i64 = (*score)[SCORE_STEPS],
        section_count: i64 = score_section_count(score)
    };
    if w.editor_help {
        draw_music_help(app, w, track_color_now);
        ret;
    }
    ensure_history(w, score);
    // Undo/redo hotkeys.
    if app.just_pressed(ACTION_UNDO) {
        if undo_history(w, score) { audio::sfx(app, audio::UI_MOVE); }
    }
    if app.just_pressed(ACTION_REDO) {
        if redo_history(w, score) { audio::sfx(app, audio::UI_MOVE); }
    }
    // Ctrl+A selects every note in the visible section; Ctrl+D deselects all.
    if app.just_pressed(ACTION_SELECT_ALL) {
        select_all_visible(w, score, channel);
        audio::sfx(app, audio::UI_CLICK);
    }
    if app.just_pressed(ACTION_DESELECT) {
        clear_selection(w);
        audio::sfx(app, audio::UI_BACK);
    }
    // Copy, cut and paste of the selected region.
    if app.input.ctrl_down && app.just_pressed(ACTION_COPY) && selection_any(w) {
        if copy_selection(score, w, channel) {
            audio::sfx(app, audio::UI_CLICK);
        }
    }
    if app.input.ctrl_down && app.just_pressed(ACTION_CUT) && selection_any(w) {
        if copy_selection(score, w, channel) {
            delete_selection(score, w, channel);
            commit_edit(w, score);
            audio::sfx(app, audio::UI_BACK);
        }
    }
    if app.input.ctrl_down && app.just_pressed(ACTION_AKIMBO) {
        if paste_clipboard(score, w, channel) {
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    // Ctrl/Shift + Up/Down moves the selected notes by an octave or a semitone.
    if selection_any(w) && (app.input.ctrl_down || app.input.shift_down) {
        let {
            sel_go_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
            sel_go_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN)
        };
        if sel_go_up || sel_go_down {
            let {
                step_rows: i64 = if app.input.ctrl_down && channel != CH_DRUMS { 12 } else { 1 },
                row_delta: i64 = if sel_go_up { 0 - step_rows } else { step_rows }
            };
            if move_selection(score, w, channel, row_delta) {
                commit_edit(w, score);
                audio::sfx(app, audio::UI_MOVE);
            }
        }
    }
    // Delete removes the note or notes under the cursor/selection.
    if app.just_pressed(ACTION_DELETE) {
        if selection_any(w) {
            delete_selection(score, w, channel);
            commit_edit(w, score);
            audio::sfx(app, audio::UI_BACK);
        } else {
            let del_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
            delete_note(score, channel, del_step, w.editor_row);
            commit_edit(w, score);
            audio::sfx(app, audio::UI_BACK);
        }
    }
    // Space (re)starts playback from the cursor, or pauses it at the exact step.
    if app.just_pressed(ACTION_SPACE) {
        if w.editor_playing {
            let pause_step: i64 = current_play_step(w, score);
            if pause_step >= 0 {
                w.editor_section = pause_step / STEPS_PER_SECTION;
                w.editor_col = pause_step % STEPS_PER_SECTION;
            }
            w.editor_playing = false;
            audio::{
                editor_music(app, w.editor_track, false),
                sfx(app, audio::UI_MENU_START),
            }
        } else {
            let {cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col};
            var space_start_step: i64 = cursor_step;
            if space_start_step < 0 { space_start_step = 0 }
            if steps > 0 && space_start_step >= steps { space_start_step = steps - 1 }
            let step_us_space: i64 = (*score)[SCORE_STEP_US];
            var step_seconds_space: f64 = (step_us_space as f64) / 1000000.0;
            if step_seconds_space <= 0.001 { step_seconds_space = 0.2 }
            w.editor_playing = true;
            w.editor_play_start = space_start_step as f64 * step_seconds_space;
            audio::{
                editor_music_from(app, w.editor_track, space_start_step),
                sfx(app, audio::UI_MENU_START),
            };
            w.editor_play_token = music_request_token();
        }
    }
    var play_step: i64 = -1;
    if w.editor_playing && steps > 0 {
        let {step_us: i64 = (*score)[SCORE_STEP_US], old_section: i64 = w.editor_section};
        var step_seconds: f64 = (step_us as f64) / 1000000.0;
        if step_seconds <= 0.001 {
            step_seconds = 0.2
        }
        let raw_elapsed: f64 = editor_elapsed_seconds(w);
        if raw_elapsed >= 0.0 {
            var elapsed: f64 = raw_elapsed;
            if elapsed < 0.0 {
                elapsed = 0.0
            }
            play_step = ((elapsed / step_seconds) as i64) % steps;
            w.editor_section = play_step / STEPS_PER_SECTION;
            if w.editor_section < 0 {
                w.editor_section = 0
            }
            if w.editor_section >= section_count {
                w.editor_section = section_count - 1
            }
            if w.editor_section != old_section {
                w.editor_sel_on = false;
                w.editor_sel_dragging = false;
            }
        }
    }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        grid_height: i64 = if channel == CH_DRUMS { EDITOR_DRUM_ROWS * EDITOR_DRUM_H } else { EDITOR_VISIBLE_ROWS * EDITOR_CELL_H }
    };
    // Clicking any control outside the grid removes the cursor focus.
    if app.input.clicked {
        let {
            click_mx: i64 = app.input.mouse_x,
            click_my: i64 = app.input.mouse_y,
            click_in_grid: bool = click_mx >= EDITOR_GRID_X && click_mx < EDITOR_GRID_X + 16 * EDITOR_CELL_W && click_my >= EDITOR_GRID_Y && click_my < EDITOR_GRID_Y + grid_height
        };
        if !click_in_grid {
            w.editor_grid_focus = false
        }
    }

    app.{
        fill_rect(0, 0, WIDTH, HEIGHT, rgb(7, 10, 24)),
        text_size(2),
        text(44, 12, "MUSIC EDITOR", rgb(255, 228, 236)),
        text_size(1),
        text(44, 30, "TRACKER - FOLLOWS THE PLAYHEAD - NOTES, LENGTHS, BPM, CHANNELS, INSTRUMENTS, FX", rgb(205, 140, 168)),
    }

    // Track chips (MENU / COMBAT / BOSS) above the transport bar.
    var track_index: i64 = 0;
    while track_index < 3 {
        if draw_chip(app,
            make_box(44 + track_index * 148, 42, 140, 26),
            track_name(track_index),
            w.editor_track == track_index,
            track_color(track_index)) {
            switch_editor_track(app, w, track_index);
            audio::sfx(app, audio::UI_MOVE);
        }
        track_index += 1;
    }

    // Transport control bar (FL Studio-like).
    let bpm_now: i64 = score_bpm(score);
    app.{
        text_size(1),
        text(44, 80, "BPM", rgb(205, 140, 168)),
    }
    if draw_chip(app, make_box(74, 74, 28, 26), "-", false, track_color_now) {
        set_bpm(score, bpm_now - 1);
        commit_edit(w, score);
        audio::sfx(app, audio::UI_MOVE);
    }
    app.number(108, 76, bpm_now, track_color_now, 3);
    if draw_chip(app, make_box(165, 74, 28, 26), "+", false, track_color_now) {
        set_bpm(score, bpm_now + 1);
        commit_edit(w, score);
        audio::sfx(app, audio::UI_MOVE);
    }
    // START: move the playhead to the beginning. It does not start playback;
    // if already playing, the song jumps back to the first step.
    if draw_chip_icon(app, make_box(210, 74, 62, 26), ICON_START, "START", track_color_now) {
        w.editor_section = 0;
        w.editor_col = 0;
        w.editor_sel_on = false;
        w.editor_sel_dragging = false;
        if w.editor_playing {
            w.editor_play_start = 0.0;
            audio::editor_music_from(app, w.editor_track, 0);
            w.editor_play_token = music_request_token();
        }
        audio::sfx(app, audio::UI_MENU_START);
    }
    // PLAY/STOP.
    if draw_chip_icon(app,
        make_box(280, 74, 62, 26),
        if w.editor_playing { ICON_STOP + 32 } else { ICON_PLAY },
        if w.editor_playing { "STOP" } else { "PLAY" },
        track_color_now) {
        if w.editor_playing {
            if play_step >= 0 {
                w.editor_section = play_step / STEPS_PER_SECTION;
                w.editor_col = play_step % STEPS_PER_SECTION;
            }
            w.editor_playing = false;
            audio::editor_music(app, w.editor_track, false);
        } else {
            let {
                play_cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col,
                play_steps: i64 = (*score)[SCORE_STEPS]
            };
            var play_start_step: i64 = play_cursor_step;
            if play_start_step < 0 { play_start_step = 0 }
            if play_steps > 0 && play_start_step >= play_steps { play_start_step = play_steps - 1 }
            let step_us_play: i64 = (*score)[SCORE_STEP_US];
            var play_step_seconds: f64 = (step_us_play as f64) / 1000000.0;
            if play_step_seconds <= 0.001 { play_step_seconds = 0.2 }
            w.editor_playing = true;
            w.editor_play_start = play_start_step as f64 * play_step_seconds;
            audio::editor_music_from(app, w.editor_track, play_start_step);
            w.editor_play_token = music_request_token();
        }
        audio::sfx(app, audio::UI_MENU_START);
    }
    // UNDO/REDO.
    if draw_chip_icon(app, make_box(350, 74, 58, 26), ICON_UNDO, "UNDO", track_color_now) {
        if undo_history(w, score) { audio::sfx(app, audio::UI_MOVE); }
    }
    if draw_chip_icon(app, make_box(416, 74, 58, 26), ICON_REDO, "REDO", track_color_now) {
        if redo_history(w, score) { audio::sfx(app, audio::UI_MOVE); }
    }
    // Mute button for selected channel.
    let channel_on: bool = channel_enabled(score, channel);
    if draw_chip_icon(app,
        make_box(486, 74, 82, 26),
        if channel_on { ICON_MUTE + 32 } else { ICON_UNMUTE },
        if channel_on { "MUTE" } else { "UNMUTE" },
        channel_color_now) {
        if w.editor_solo_active {
            // Deactivate solo first so the other channels keep their state.
            solo_channel(w, score, w.editor_solo_channel);
        }
        toggle_channel_enabled(score, channel);
        commit_edit(w, score);
        audio::sfx(app, audio::UI_CLICK);
    }
    if draw_chip_icon(app, make_box(576, 74, 80, 26), ICON_CLEAR, "CLEAR", channel_color_now) {
        clear_section(score, channel, w.editor_section);
        clear_selection(w);
        commit_edit(w, score);
        audio::sfx(app, audio::UI_BACK);
    }
    // Save all three scores to the binary song file.
    if draw_chip_icon(app,
        make_box(664, 74, 84, 26),
        ICON_COPY,
        if app.time - w.editor_save_flash < 1.5 { "SAVED" } else { "SAVE" },
        track_color_now) {
        w.editor_save_requested = true;
        audio::sfx(app, audio::UI_CLICK);
    }
    if draw_chip(app, make_box(756, 74, 74, 26), "HELP", false, track_color_now) {
        w.editor_help = true;
        audio::sfx(app, audio::UI_CLICK);
    }

    // Channel chips with a colored usage bar for each instrument.
    var channel_index: i64 = 0;
    while channel_index < EDITOR_CHANNELS {
        let {chan_x: i64 = 44 + channel_index * 100, chan_y: i64 = 104};
        if draw_chip(app,
            make_box(chan_x, chan_y, 92, 26),
            channel_name(channel_index),
            w.editor_layer == channel_index,
            channel_color(channel_index)) {
            let now_time: f64 = app.time;
            if w.editor_last_channel == channel_index && now_time - w.editor_last_channel_time < 0.35 {
                // Double click: solo this channel; double click again restores all.
                w.editor_layer = channel_index;
                if w.editor_layer == CH_DRUMS && w.editor_row >= EDITOR_DRUM_ROWS {
                    w.editor_row = 0
                }
                clear_selection(w);
                solo_channel(w, score, channel_index);
                commit_edit(w, score);
                w.editor_last_channel = -1;
                resync_editor_audio(app, w, score);
                audio::sfx(app, audio::UI_CLICK);
            } else {
                w.editor_layer = channel_index;
                if w.editor_layer == CH_DRUMS && w.editor_row >= EDITOR_DRUM_ROWS {
                    w.editor_row = 0
                }
                clear_selection(w);
                w.editor_last_channel = channel_index;
                w.editor_last_channel_time = now_time;
                audio::sfx(app, audio::UI_MOVE);
            }
        }
        let {
            used: i64 = channel_usage_count(score, channel_index, w.editor_section),
            usage_color: u32 = channel_color(channel_index),
            bar_x: i64 = chan_x + 4,
            bar_y: i64 = chan_y + 21,
            bar_bg: u32 = rgb(10, 14, 24),
            bar_w: i64 = 84
        };
        app.fill_rect(bar_x, bar_y, bar_w, 3, bar_bg);
        if used > 0 {
            var fill_w: i64 = bar_w * used / STEPS_PER_SECTION;
            if fill_w < 4 { fill_w = 4 }
            app.fill_rect(bar_x, bar_y, fill_w, 3, usage_color);
        }
        if w.editor_playing && play_step >= 0 && channel_step_has_note(score,
            channel_index,
            play_step) {
            app.fill_rect(bar_x, bar_y, bar_w, 3, rgb(255, 255, 255));
        }
        channel_index += 1;
    }
    // Section selector: previous/next chips, adaptive number chips and add/remove buttons.
    if draw_chip(app, make_box(44, 134, 34, 26), "<", false, channel_color_now) {
        seek_editor_section(app, w, score, (w.editor_section + section_count - 1) % section_count);
        audio::sfx(app, audio::UI_MOVE);
    }
    let {
        sec_area_x: i64 = 84,
        sec_area_end: i64 = 700,
        sec_area_w: i64 = sec_area_end - sec_area_x,
        sec_gap: i64 = 2,
        sec_min_w: i64 = 20,
        sec_max_w: i64 = 64,
        sec_dots_w: i64 = 20
    };
    var {
        sec_chip_w: i64 = sec_min_w,
        sec_start: i64 = 0,
        sec_visible: i64 = section_count,
        sec_left_dots: bool = false,
        sec_right_dots: bool = false
    };
    if section_count > 0 {
        let needed_w: i64 = section_count * sec_min_w + (section_count - 1) * sec_gap;
        if needed_w <= sec_area_w {
            sec_chip_w = (sec_area_w - (section_count - 1) * sec_gap) / section_count;
            if sec_chip_w > sec_max_w { sec_chip_w = sec_max_w }
        } else {
            sec_chip_w = sec_min_w;
            let slot_count: i64 = max_i64(1,
                (sec_area_w - 2 * sec_dots_w - 2 * sec_gap) / (sec_min_w + sec_gap));
            sec_visible = min_i64(section_count, slot_count);
            sec_start = w.editor_section - sec_visible / 2;
            if sec_start < 0 { sec_start = 0 }
            if sec_start > section_count - sec_visible { sec_start = section_count - sec_visible }
            sec_left_dots = sec_start > 0;
            sec_right_dots = sec_start + sec_visible < section_count;
        }
    }
    var sec_draw_x: i64 = sec_area_x;
    if sec_left_dots {
        draw_chip_state(app,
            make_box(sec_draw_x, 134, sec_dots_w, 26),
            "...",
            0,
            channel_color_now);
        if app.input.clicked && app.hovered(sec_draw_x, 134, sec_dots_w, 26) {
            seek_editor_section(app, w, score, sec_start - 1);
            audio::sfx(app, audio::UI_MOVE);
        }
        sec_draw_x += sec_dots_w + sec_gap;
    }
    var section_index: i64 = sec_start;
    while section_index < sec_start + sec_visible {
        let {
            sx: i64 = sec_draw_x,
            section_active: bool = w.editor_section == section_index,
            section_hot: bool = app.hovered(sx, 134, sec_chip_w, 26)
        };
        var {face: u32 = rgb(14, 20, 38), edge: u32 = rgb(46, 62, 92)};
        if section_active {
            face = mix(track_color_now, rgb(8, 10, 18), 0.5);
            edge = track_color_now;
        } else if section_hot {
            face = rgb(28, 44, 76);
            edge = rgb(160, 210, 232);
        }
        app.{
            fill_rect(sx, 134, sec_chip_w, 26, face),
            rect(sx, 134, sec_chip_w, 26, edge),
            text_size(1),
        }
        let number_value: i64 = section_index + 1;
        app.number(sx + (sec_chip_w - number_width(number_value, 1)) / 2,
            144,
            number_value,
            if section_active { rgb(240, 250, 255) } else { rgb(210, 150, 175) },
            1);
        if section_hot && app.input.clicked {
            seek_editor_section(app, w, score, section_index);
            audio::sfx(app, audio::UI_MOVE);
        }
        sec_draw_x += sec_chip_w + sec_gap;
        section_index += 1;
    }
    if sec_right_dots {
        draw_chip_state(app,
            make_box(sec_draw_x, 134, sec_dots_w, 26),
            "...",
            0,
            channel_color_now);
        if app.input.clicked && app.hovered(sec_draw_x, 134, sec_dots_w, 26) {
            seek_editor_section(app, w, score, sec_start + sec_visible);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if draw_chip(app, make_box(706, 134, 34, 26), ">", false, channel_color_now) {
        seek_editor_section(app, w, score, (w.editor_section + 1) % section_count);
        audio::sfx(app, audio::UI_MOVE);
    }
    if draw_chip(app, make_box(746, 134, 34, 26), "+", false, channel_color_now) {
        if add_editor_section(score) {
            commit_edit(w, score);
            resync_editor_audio(app, w, score);
            seek_editor_section(app, w, score, section_count);
            audio::sfx(app, audio::UI_MOVE);
        } else {
            audio::sfx(app, audio::UI_BACK);
        }
        if w.editor_section >= section_count + 1 {
            w.editor_section = section_count
        }
    }
    if draw_chip(app, make_box(786, 134, 34, 26), "-", false, channel_color_now) {
        if remove_editor_section(score, w.editor_section) {
            commit_edit(w, score);
            seek_editor_section(app, w, score, w.editor_section);
            audio::sfx(app, audio::UI_BACK);
        } else {
            audio::sfx(app, audio::UI_BACK);
        }
    }
    // Instrument (wave) chips for the selected channel.
    app.{
        text_size(1),
        text(44, 171, "INST", rgb(205, 140, 168)),
    }
    if channel == CH_DRUMS {
        app.{
            text_size(1),
            text(552, 171, "ROW", rgb(205, 140, 168)),
            text(580, 171, drum_name(w.editor_row), rgb(255, 240, 250)),
        }
    }
    var wave_index: i64 = 0;
    while wave_index < EDITOR_WAVES {
        let wave_active: bool = if channel == CH_DRUMS {
            drum_wave(score, w.editor_row) == wave_index
        } else {
            channel_wave(score, channel) == wave_index
        };
        if draw_chip(app,
            make_box(90 + wave_index * 74, 164, 68, 22),
            wave_name(wave_index),
            wave_active,
            channel_color_now) {
            if channel == CH_DRUMS {
                set_drum_wave(score, w.editor_row, wave_index);
            } else {
                set_channel_wave(score, channel, wave_index);
            }
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
        wave_index += 1;
    }
    // Channel-wide default effects.
    app.{
        text_size(1),
        text(44, 197, "FX", rgb(205, 140, 168)),
    }
    var effect_index: i64 = 0;
    while effect_index < EDITOR_EFFECTS {
        let {
            bit: i64 = effect_bit(effect_index),
            active: bool = channel_fx(score, channel) & bit != 0
        };
        if draw_chip(app,
            make_box(90 + effect_index * 86, 190, 80, 22),
            effect_name(effect_index),
            active,
            channel_color_now) {
            toggle_channel_fx(score, channel, bit);
            commit_edit(w, score);
            audio::sfx(app, audio::UI_CLICK);
        }
        effect_index += 1;
    }

    // Mouse wheel scrolls the piano roll and its scrollbar (negative up,
    // positive down).
    if channel != CH_DRUMS && app.input.wheel != 0 && !w.editor_scroll_drag {
        let wheel_mx: i64 = app.input.mouse_x;
        let wheel_my: i64 = app.input.mouse_y;
        let wheel_bottom: i64 = EDITOR_GRID_Y + EDITOR_VISIBLE_ROWS * EDITOR_CELL_H;
        let wheel_over: bool = wheel_mx >= EDITOR_GRID_X - 80 && wheel_mx <= EDITOR_SB_X + EDITOR_SB_W + 8 && wheel_my >= EDITOR_GRID_Y && wheel_my <= wheel_bottom;
        if wheel_over {
            let wheel_max: i64 = EDITOR_ROWS - EDITOR_VISIBLE_ROWS;
            w.editor_scroll += app.input.wheel * 3;
            if w.editor_scroll < 0 { w.editor_scroll = 0 }
            if w.editor_scroll > wheel_max { w.editor_scroll = wheel_max }
        }
    }
    // Scrollbar click and drag for pitched channels.
    if channel != CH_DRUMS {
        let {
            sb_track_h: i64 = EDITOR_VISIBLE_ROWS * EDITOR_CELL_H,
            sb_thumb_h: i64 = max_i64(18, sb_track_h * EDITOR_VISIBLE_ROWS / EDITOR_ROWS),
            sb_mx: i64 = app.input.mouse_x,
            sb_my: i64 = app.input.mouse_y,
            sb_in: bool = sb_mx >= EDITOR_SB_X - 5 && sb_mx <= EDITOR_SB_X + EDITOR_SB_W + 5 && sb_my >= EDITOR_GRID_Y && sb_my <= EDITOR_GRID_Y + sb_track_h
        };
        if app.input.clicked && sb_in {
            w.editor_scroll_drag = true
        }
        if w.editor_scroll_drag {
            if !app.input.mouse_down {
                w.editor_scroll_drag = false
            } else {
                let {
                    sb_span: i64 = max_i64(1, sb_track_h - sb_thumb_h),
                    sb_max: i64 = EDITOR_ROWS - EDITOR_VISIBLE_ROWS
                };
                var sb_rel: i64 = sb_my - EDITOR_GRID_Y - sb_thumb_h / 2;
                if sb_rel < 0 { sb_rel = 0 }
                if sb_rel > sb_span { sb_rel = sb_span }
                w.editor_scroll = sb_rel * sb_max / sb_span;
                if w.editor_scroll < 0 { w.editor_scroll = 0 }
                if w.editor_scroll > sb_max { w.editor_scroll = sb_max }
            }
        }
    }
    if channel == CH_DRUMS {
        draw_drum_grid(app, w, score, channel, channel_color_now);
    } else {
        draw_pitch_grid(app, w, score, channel, channel_color_now);
    }
    if w.editor_playing && play_step >= section_first && play_step < section_first + 16 {
        let {
            play_col: i64 = play_step - section_first,
            play_x: i64 = EDITOR_GRID_X + play_col * EDITOR_CELL_W + 19,
            play_color: u32 = mix(track_color_now, rgb(8, 10, 24), 0.35)
        };
        app.fill_rect(play_x, EDITOR_GRID_Y - 6, 2, grid_height + 12, play_color);
    }
    app.rect(EDITOR_GRID_X - 1,
        EDITOR_GRID_Y - 1,
        EDITOR_CELL_W * 16 + 2,
        grid_height + 1,
        rgb(120, 82, 110));

    let {
        readout_cursor_step: i64 = section_first + w.editor_col,
        cursor_pitch: i64 = EDITOR_HIGH_PITCH - w.editor_row
    };
    var cursor_has_note: bool = false;
    if readout_cursor_step < steps {
        if channel == CH_DRUMS {
            let code: i64 = note_at(score, CH_DRUMS, readout_cursor_step);
            cursor_has_note = code & drum_bit(w.editor_row) != 0;
        } else {
            cursor_has_note = note_at(score, channel, readout_cursor_step) == cursor_pitch
        }
    }

    // Right readout: cursor pitch or drum row.
    app.{
        text_size(1),
        text(846, 88, "CURSOR", rgb(205, 140, 168)),
    }
    if channel == CH_DRUMS {
        app.{
            text_size(2),
            text(846, 106, drum_name(w.editor_row), channel_color_now),
        }
    } else {
        app.{
            text_size(2),
            text(846, 106, pitch_letter(pitch_semitone(cursor_pitch)), channel_color_now),
        }
        app.number(874, 102, pitch_octave(cursor_pitch), channel_color_now, 2);
    }

    // Actual note stored at the cursor step, so a click on a note shows it.
    app.{
        text_size(1),
        text(846, 124, "NOTE", rgb(205, 140, 168)),
    }
    let note_step: i64 = section_first + w.editor_col;
    if channel == CH_DRUMS {
        let note_code: i64 = if note_step < steps { note_at(score, channel, note_step) } else { 0 };
        app.{
            text_size(1),
            text(846, 136, drum_hits_label(note_code), channel_color_now),
        }
    } else {
        let note_value: i64 = if note_step < steps { note_at(score, channel, note_step) } else { NOTE_REST };
        if note_value == NOTE_REST {
            app.{
                text_size(2),
                text(846, 136, "-", rgb(170, 120, 140)),
            }
        } else {
            app.{
                text_size(2),
                text(846, 136, pitch_letter(pitch_semitone(note_value)), channel_color_now),
            }
            app.number(874, 132, pitch_octave(note_value), channel_color_now, 2);
        }
    }

    // Selected note length.
    app.{
        text_size(1),
        text(846, 162, "LEN", rgb(205, 140, 168)),
    }
    if cursor_has_note && is_pitched(channel) {
        app.number(846,
            178,
            note_length(score, channel, readout_cursor_step),
            channel_color_now,
            2);
    } else {
        app.{
            text_size(2),
            text(846, 178, "-", rgb(170, 120, 140)),
        }
    }
    let {
        minus_hit: bool = draw_chip(app, make_box(846, 200, 36, 24), "-", false, channel_color_now),
        plus_hit: bool = draw_chip(app, make_box(888, 200, 36, 24), "+", false, channel_color_now)
    };
    let {
        key_shorter: bool = app.just_pressed(ACTION_PAUSE),
        key_longer: bool = app.just_pressed(ACTION_USE),
        want_shorter: bool = minus_hit || key_shorter,
        want_longer: bool = plus_hit || key_longer
    };
    if want_shorter {
        if adjust_note_length(score, channel, readout_cursor_step, -1) {
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if want_longer {
        if adjust_note_length(score, channel, readout_cursor_step, 1) {
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }

    // Per-note effect override for the step under the cursor.
    app.{
        text_size(1),
        text(846, 230, "NOTE FX", rgb(205, 140, 168)),
    }
    var note_effect_index: i64 = 0;
    while note_effect_index < EDITOR_EFFECTS {
        let {
            note_bit: i64 = effect_bit(note_effect_index),
            chip_x: i64 = 846 + note_effect_index % 2 * 42,
            chip_y: i64 = 246 + note_effect_index / 2 * 24,
            chip_state: i64 = target_fx_state(score, w, channel, note_bit)
        };
        if draw_chip_state(app,
            make_box(chip_x, chip_y, 36, 20),
            effect_name(note_effect_index),
            chip_state,
            channel_color_now) {
            if target_has_notes(w, score, channel) {
                apply_target_fx(score, w, channel, note_bit);
                commit_edit(w, score);
                audio::sfx(app, audio::UI_CLICK);
            }
        }
        note_effect_index += 1;
    }
    let fx_default_active: bool = target_fx_default_all(score, w, channel);
    if draw_chip(app, make_box(888, 294, 36, 20), "DEF", fx_default_active, channel_color_now) {
        if target_has_notes(w, score, channel) {
            reset_target_fx(score, w, channel);
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if target_has_notes(w, score, channel) {
        app.{
            text_size(1),
            text(846, 324, if w.editor_sel_on { "SEL FX" } else if note_fx_custom(score, channel, readout_cursor_step) { "CUSTOM" } else { "DEFAULT" }, rgb(200, 160, 190)),
        }
    }

    // Per-note instrument override: click a wave to give the note(s) under
    // the cursor/selection their own wave; click again to inherit.
    app.{
        text_size(1),
        text(846, 410, "NOTE INST", rgb(205, 140, 168)),
    }
    var note_wave_index: i64 = 0;
    while note_wave_index < EDITOR_WAVES {
        let {
            nw_x: i64 = 846 + note_wave_index % 3 * 32,
            nw_y: i64 = 424 + note_wave_index / 3 * 22,
            nw_state: i64 = target_note_wave_state(score, w, channel, note_wave_index)
        };
        if draw_chip_state(app,
            make_box(nw_x, nw_y, 28, 18),
            wave_name(note_wave_index),
            nw_state,
            channel_color_now) {
            if target_has_notes(w, score, channel) {
                apply_target_note_wave(score, w, channel, note_wave_index);
                commit_edit(w, score);
                audio::sfx(app, audio::UI_CLICK);
            }
        }
        note_wave_index += 1;
    }

    // Selection readout and batch operations for the dragged notes.
    app.{
        text_size(1),
        text(846, 342, "SEL", rgb(205, 140, 168)),
    }
    app.number(882, 342, selection_note_count(w, score, channel), channel_color_now, 1);
    if draw_chip_icon(app, make_box(846, 360, 30, 20), ICON_UP, "UP", channel_color_now) {
        if w.editor_sel_on && move_selection(score, w, channel, -1) {
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if draw_chip_icon(app, make_box(879, 360, 40, 20), ICON_DOWN, "DOWN", channel_color_now) {
        if w.editor_sel_on && move_selection(score, w, channel, 1) {
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if draw_chip_icon(app, make_box(922, 360, 34, 20), ICON_DEL, "DEL", channel_color_now) {
        if w.editor_sel_on {
            delete_selection(score, w, channel);
            commit_edit(w, score);
            audio::sfx(app, audio::UI_BACK);
        }
    }
    if draw_chip_icon(app, make_box(846, 384, 36, 20), ICON_COPY, "COPY", channel_color_now) {
        if w.editor_sel_on {
            if copy_selection(score, w, channel) {
                audio::sfx(app, audio::UI_CLICK);
            }
        }
    }
    if draw_chip_icon(app, make_box(885, 384, 30, 20), ICON_CUT, "CUT", channel_color_now) {
        if w.editor_sel_on {
            if copy_selection(score, w, channel) {
                delete_selection(score, w, channel);
                commit_edit(w, score);
                audio::sfx(app, audio::UI_BACK);
            }
        }
    }
    if draw_chip_icon(app, make_box(918, 384, 40, 20), ICON_PASTE, "PASTE", channel_color_now) {
        if paste_clipboard(score, w, channel) {
            commit_edit(w, score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }

    // Enter toggles the cell under the cursor; Space plays from the cursor.
    if app.just_pressed(ACTION_ACCEPT) && !(app.just_pressed(ACTION_SPACE)) {
        if channel == CH_DRUMS {
            if toggle_drum_bit(score, channel, readout_cursor_step, w.editor_row) {
                commit_edit(w, score);
                audio::sfx(app, audio::SHOT_LIGHT);
            }
        } else if toggle_cell(score, channel, readout_cursor_step, cursor_pitch) {
            commit_edit(w, score);
            audio::sfx(app, audio::SHOT_LIGHT);
        }
    }
    // Click and drag selects notes. A plain click clears the stack and selects
    // only that note; Ctrl+Click toggles a note in/out of the stack.
    let {mx: i64 = app.input.mouse_x, my: i64 = app.input.mouse_y};
    let {
        in_x: bool = mx >= EDITOR_GRID_X && mx < EDITOR_GRID_X + 16 * EDITOR_CELL_W,
        grid_bottom: i64 = EDITOR_GRID_Y + grid_height,
        drum_cell: bool = channel != CH_DRUMS || (my - EDITOR_GRID_Y) % EDITOR_DRUM_H < EDITOR_DRUM_CELL_H,
        in_grid: bool = in_x && my >= EDITOR_GRID_Y && my < grid_bottom && drum_cell
    };
    if app.input.clicked && in_grid {
        let {
            click_col: i64 = (mx - EDITOR_GRID_X) / EDITOR_CELL_W,
            click_row: i64 = if channel == CH_DRUMS { (my - EDITOR_GRID_Y) / EDITOR_DRUM_H } else { clamp_pitch_row(w.editor_scroll + (my - EDITOR_GRID_Y) / EDITOR_CELL_H) }
        };
        let click_has_note: bool = cell_has_note(w, score, channel, click_col, click_row);
        w.editor_col = click_col;
        w.editor_row = click_row;
        w.editor_grid_focus = true;
        ensure_row_visible(w);
        if app.input.ctrl_down {
            if !w.editor_sel_on {
                clear_selection(w);
            }
            if click_has_note {
                toggle_select_cell(w, click_col, click_row);
                if w.editor_sel_on {
                    w.editor_sel_dragging = false
                }
            }
        } else {
            clear_selection(w);
            if click_has_note {
                select_cell(w, click_col, click_row);
            }
            w.editor_sel_col0 = click_col;
            w.editor_sel_row0 = click_row;
            w.editor_sel_col1 = click_col;
            w.editor_sel_row1 = click_row;
            w.editor_sel_dragging = true;
        }
        audio::sfx(app, audio::UI_MOVE);
    } else if w.editor_sel_dragging && app.input.mouse_down {
        // The starting cell loses the cursor focus while dragging, but the
        // selected notes stay highlighted by the selection rectangle.
        w.editor_grid_focus = false;
        if channel != CH_DRUMS {
            // Auto-scroll while dragging near or past the top/bottom edge, so
            // notes outside the visible window can be added to the selection.
            let {edge_zone: i64 = 22, max_scroll: i64 = EDITOR_ROWS - EDITOR_VISIBLE_ROWS};
            var scroll_step: i64 = 0;
            if my < EDITOR_GRID_Y + edge_zone {
                scroll_step = 1 + (EDITOR_GRID_Y + edge_zone - my) / 24;
                if scroll_step > 4 { scroll_step = 4 }
                w.editor_scroll -= scroll_step;
                if w.editor_scroll < 0 { w.editor_scroll = 0 }
            } else if my > grid_bottom - edge_zone {
                scroll_step = 1 + (my - (grid_bottom - edge_zone)) / 24;
                if scroll_step > 4 { scroll_step = 4 }
                w.editor_scroll += scroll_step;
                if w.editor_scroll > max_scroll { w.editor_scroll = max_scroll }
            }
            var drag_col: i64 = (mx - EDITOR_GRID_X) / EDITOR_CELL_W;
            if drag_col < 0 { drag_col = 0 }
            if drag_col > 15 { drag_col = 15 }
            var drag_row: i64 = 0;
            if my <= EDITOR_GRID_Y {
                drag_row = w.editor_scroll
            } else if my >= grid_bottom {
                drag_row = w.editor_scroll + EDITOR_VISIBLE_ROWS - 1
            } else {
                drag_row = w.editor_scroll + (my - EDITOR_GRID_Y) / EDITOR_CELL_H
            }
            if drag_row < 0 { drag_row = 0 }
            if drag_row >= EDITOR_ROWS { drag_row = EDITOR_ROWS - 1 }
            w.editor_sel_col0 = w.editor_col;
            w.editor_sel_row0 = w.editor_row;
            w.editor_sel_col1 = drag_col;
            w.editor_sel_row1 = drag_row;
            select_drag_rectangle(w, score, channel, app.input.ctrl_down);
        } else if in_grid {
            let {
                drum_drag_col: i64 = (mx - EDITOR_GRID_X) / EDITOR_CELL_W,
                drum_drag_row: i64 = (my - EDITOR_GRID_Y) / EDITOR_DRUM_H
            };
            w.editor_sel_col0 = w.editor_col;
            w.editor_sel_row0 = w.editor_row;
            w.editor_sel_col1 = drum_drag_col;
            w.editor_sel_row1 = drum_drag_row;
            select_drag_rectangle(w, score, channel, app.input.ctrl_down);
        }
    } else if w.editor_sel_dragging && !app.input.mouse_down {
        w.editor_sel_dragging = false
    }
    // A soft pulse marker in the corner while preview is playing.
    if w.editor_playing {
        let pulse: i64 = (sin(app.time * 5.0) * 4.0) as i64;
        app.{
            fill_circle(WIDTH - 44, 34, 9 + pulse, mix(track_color_now, rgb(20, 20, 40), 0.3)),
            fill_circle(WIDTH - 44, 34, 6, track_color_now),
        }
    }
}

pub fn draw_music_editor(
    app: &mut App,
    w: &mut World,
    menu: &mut i64[],
    combat: &mut i64[],
    boss: &mut i64[]) {
    if w.editor_track < 0 || w.editor_track > 2 {
        w.editor_track = 0
    }
    if w.editor_layer < 0 || w.editor_layer >= EDITOR_CHANNELS {
        w.editor_layer = 0
    }
    let {
        track_sections: i64 = if w.editor_track == 0 { (*menu)[SCORE_SECTIONS] } else if w.editor_track == 1 { (*combat)[SCORE_SECTIONS] } else { (*boss)[SCORE_SECTIONS] }
    };
    let safe_sections: i64 = if track_sections > 0 { track_sections } else { 1 };
    if w.editor_section < 0 || w.editor_section >= safe_sections {
        w.editor_section = 0
    }
    if w.editor_col < 0 {
        w.editor_col = 0
    }
    if w.editor_col > 15 {
        w.editor_col = 15
    }
    if w.editor_layer == CH_DRUMS {
        if w.editor_row < 0 || w.editor_row >= EDITOR_DRUM_ROWS {
            w.editor_row = 0
        }
    } else {
        if w.editor_row < 0 {
            w.editor_row = 0
        }
        if w.editor_row >= EDITOR_ROWS {
            w.editor_row = EDITOR_ROWS - 1
        }
        if w.editor_scroll < 0 {
            w.editor_scroll = 0
        }
        if w.editor_scroll > EDITOR_ROWS - EDITOR_VISIBLE_ROWS {
            w.editor_scroll = EDITOR_ROWS - EDITOR_VISIBLE_ROWS
        }
    }
    if app.just_pressed(ACTION_CANCEL) || app.just_pressed(ACTION_MENU) {
        if w.editor_help {
            w.editor_help = false;
            audio::sfx(app, audio::UI_BACK);
            ret;
        }
        w.editor_playing = false;
        audio::editor_music(app, w.editor_track, false);
        app.go_to(SCENE_MENU);
        ret;
    }
    if w.editor_help {
        if w.editor_playing {
            audio::editor_music(app, w.editor_track, true);
        } else {
            audio::editor_music(app, w.editor_track, false);
        }
        if w.editor_track == 0 {
            draw_music_editor_body(app, w, menu);
        } else if w.editor_track == 1 {
            draw_music_editor_body(app, w, combat);
        } else {
            draw_music_editor_body(app, w, boss);
        }
        ret;
    }
    if app.just_pressed(ACTION_WEAPON_1) {
        switch_editor_track(app, w, 0);
        audio::sfx(app, audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_WEAPON_2) {
        switch_editor_track(app, w, 1);
        audio::sfx(app, audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_WEAPON_3) {
        switch_editor_track(app, w, 2);
        audio::sfx(app, audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_AKIMBO) && !app.input.ctrl_down {
        w.editor_layer = (w.editor_layer + 1) % EDITOR_CHANNELS;
        if w.editor_layer == CH_DRUMS && w.editor_row >= EDITOR_DRUM_ROWS {
            w.editor_row = 0
        }
        clear_selection(w);
        ensure_row_visible(w);
        audio::sfx(app, audio::UI_MOVE);
    }
    let {
        jp_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        jp_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT),
        jp_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
        jp_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN),
        held_left: bool = app.input.held & (ACTION_LEFT | ACTION_FIRE_LEFT) != 0,
        held_right: bool = app.input.held & (ACTION_RIGHT | ACTION_FIRE_RIGHT) != 0,
        held_up: bool = app.input.held & (ACTION_UP | ACTION_FIRE_UP) != 0,
        held_down: bool = app.input.held & (ACTION_DOWN | ACTION_FIRE_DOWN) != 0
    };
    var {
        go_left: bool = jp_left,
        go_right: bool = jp_right,
        go_up: bool = jp_up,
        go_down: bool = jp_down
    };
    // Key repeat while an arrow is held: first repeat after a short delay.
    var arrow_dir: i64 = 0;
    if jp_up { arrow_dir = 1 } else if jp_down { arrow_dir = 2 } else if jp_left { arrow_dir = 3 } else if jp_right { arrow_dir = 4 }
    if arrow_dir != 0 {
        w.editor_repeat_code = arrow_dir;
        w.editor_repeat_at = app.time + EDITOR_REPEAT_DELAY;
    } else if w.editor_repeat_code != 0 {
        let {
            code: i64 = w.editor_repeat_code,
            still_held: bool = if code == 1 { held_up } else if code == 2 { held_down } else if code == 3 { held_left } else { held_right }
        };
        if !still_held {
            w.editor_repeat_code = 0
        } else if app.time >= w.editor_repeat_at {
            if code == 1 { go_up = true }
            if code == 2 { go_down = true }
            if code == 3 { go_left = true }
            if code == 4 { go_right = true }
            w.editor_repeat_at = app.time + EDITOR_REPEAT_RATE;
        }
    }
    if go_left || go_right {
        if app.input.ctrl_down {
            if go_left {
                w.editor_section = (w.editor_section + safe_sections - 1) % safe_sections
            } else {
                w.editor_section = (w.editor_section + 1) % safe_sections
            }
        } else {
            let step_cols: i64 = if app.input.shift_down { 4 } else { 1 };
            var cursor_pos: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
            if go_left {
                cursor_pos -= step_cols
            } else {
                cursor_pos += step_cols
            }
            let max_pos: i64 = safe_sections * STEPS_PER_SECTION - 1;
            if cursor_pos < 0 {
                cursor_pos = 0
            }
            if cursor_pos > max_pos {
                cursor_pos = max_pos
            }
            w.editor_section = cursor_pos / STEPS_PER_SECTION;
            w.editor_col = cursor_pos % STEPS_PER_SECTION;
        }
        audio::sfx(app, audio::UI_MOVE);
    }
    let {
        move_sel_mod: bool = w.editor_sel_on && (app.input.ctrl_down || app.input.shift_down),
        sel_up: bool = go_up && move_sel_mod,
        sel_down: bool = go_down && move_sel_mod
    };
    let max_row: i64 = if w.editor_layer == CH_DRUMS { EDITOR_DRUM_ROWS - 1 } else { EDITOR_ROWS - 1 };
    if go_up && !sel_up && w.editor_row > 0 {
        w.editor_row -= 1;
        ensure_row_visible(w);
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_down && !sel_down && w.editor_row < max_row {
        w.editor_row += 1;
        ensure_row_visible(w);
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_left || go_right || go_up || go_down {
        w.editor_grid_focus = true
    }
    if go_left || go_right || go_up && !sel_up || go_down && !sel_down {
        clear_selection(w);
    }
    if w.editor_playing {
        audio::editor_music(app, w.editor_track, true);
    } else {
        audio::editor_music(app, w.editor_track, false);
    }
    if w.editor_track == 0 {
        draw_music_editor_body(app, w, menu);
    } else if w.editor_track == 1 {
        draw_music_editor_body(app, w, combat);
    } else {
        draw_music_editor_body(app, w, boss);
    }
    if w.editor_save_requested {
        w.editor_save_requested = false;
        let save_failure: error? = music::save_songs(menu, combat, boss);
        if save_failure == null {
            w.editor_save_flash = app.time;
            audio::sfx(app, audio::UI_MENU_START);
        } else {
            audio::sfx(app, audio::UI_BACK);
        }
    }
}
