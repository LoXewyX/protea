// Music editor: a tracker-style view of the three score tables.
// Edit notes and their lengths on every channel, switch channels on or off
// globally, pick any synth wave as instrument, set per-channel effects and
// override the effect of each note. BPM is editable per track. PLAY previews
// the edited score live; the view follows the playing section while music runs.

use std::{gfx::{mix, rgb}, math::sin};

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
        NOTE_REST,
        SCORE_CONFIG_ENABLE,
        SCORE_CONFIG_FX,
        SCORE_CONFIG_WAVES,
        SCORE_HEADER,
        SCORE_SECTIONS,
        SCORE_STEP_US,
        SCORE_STEPS,
        STEPS_PER_SECTION,
    },
    number_width,
    text_width,
    SCENE_MENU,
};

use orb_drift::{core::{HEIGHT, WIDTH, World}, framework::audio};

const {
    EDITOR_SECTIONS: i64 = 16,
    EDITOR_HIGH_PITCH: i64 = 24,
    EDITOR_LOW_PITCH: i64 = -24,
    EDITOR_ROWS: i64 = 49,
    EDITOR_CELL_W: i64 = 44,
    EDITOR_CELL_H: i64 = 7,
    EDITOR_GRID_X: i64 = 126,
    EDITOR_GRID_Y: i64 = 204,
    EDITOR_DRUM_ROWS: i64 = 3,
    EDITOR_DRUM_H: i64 = 24,
    EDITOR_CHANNELS: i64 = 6,
    EDITOR_WAVES: i64 = 6,
    EDITOR_EFFECTS: i64 = 5,
    EDITOR_MIN_BPM: i64 = 40,
    EDITOR_MAX_BPM: i64 = 240,
    EDITOR_HISTORY_DEPTH: i64 = 12,
    EDITOR_SCORE_SIZE: i64 = 5000,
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
        0 => 255 |> rgb(110, 220),
        1 => 110 |> rgb(255, 140),
        _ => 132 |> rgb(255, 96),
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
        CH_LEAD => 255 |> rgb(124, 232),
        CH_BASS => 96 |> rgb(255, 186),
        CH_PADS => 168 |> rgb(132, 240),
        CH_ARP => 210 |> rgb(255, 120),
        CH_DRUMS => 110 |> rgb(255, 96),
        _ => 255 |> rgb(120, 176),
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
    (score |> notes_offset()) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn note_fx_offset(score: &i64[]) -> i64 {
    (score |> lengths_offset()) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn config_offset(score: &i64[]) -> i64 {
    (score |> note_fx_offset()) + CHANNEL_COUNT * (*score)[SCORE_STEPS]
}

fn note_index(score: &i64[], channel: i64, step: i64) -> i64 {
    (score |> notes_offset()) + channel * (*score)[SCORE_STEPS] + step
}

fn length_index(score: &i64[], channel: i64, step: i64) -> i64 {
    (score |> lengths_offset()) + channel * (*score)[SCORE_STEPS] + step
}

fn fx_index(score: &i64[], channel: i64, step: i64) -> i64 {
    (score |> note_fx_offset()) + channel * (*score)[SCORE_STEPS] + step
}

fn note_at(score: &i64[], channel: i64, step: i64) -> i64 {
    let index: i64 = score |> note_index(channel, step);
    (*score)[index]
}

fn set_note(score: &mut i64[], channel: i64, step: i64, value: i64) {
    let index: i64 = score |> note_index(channel, step);
    (*score)[index] = value;
}

fn note_length(score: &i64[], channel: i64, step: i64) -> i64 {
    if !is_pitched(channel) {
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
    if !is_pitched(channel) {
        ret
    }
    var next: i64 = value;
    if next < 1 {
        next = 1
    }
    if next > MAX_NOTE_LEN {
        next = MAX_NOTE_LEN
    }
    let index: i64 = score |> length_index(channel, step);
    (*score)[index] = next;
}

fn note_fx_raw(score: &i64[], channel: i64, step: i64) -> i64 {
    (*score)[fx_index(score, channel, step)]
}

fn set_note_fx_raw(score: &mut i64[], channel: i64, step: i64, value: i64) {
    let index: i64 = score |> fx_index(channel, step);
    (*score)[index] = value;
}

fn channel_wave(score: &i64[], channel: i64) -> i64 {
    (*score)[config_offset(score) + SCORE_CONFIG_WAVES + channel]
}

fn set_channel_wave(score: &mut i64[], channel: i64, wave: i64) {
    let index: i64 = (score |> config_offset()) + SCORE_CONFIG_WAVES + channel;
    (*score)[index] = wave;
}

fn channel_fx(score: &i64[], channel: i64) -> i64 {
    (*score)[config_offset(score) + SCORE_CONFIG_FX + channel]
}

fn toggle_channel_fx(score: &mut i64[], channel: i64, bit: i64) {
    let {
        index: i64 = (score |> config_offset()) + SCORE_CONFIG_FX + channel,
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
    let index: i64 = (score |> config_offset()) + SCORE_CONFIG_ENABLE + channel;
    (*score)[index] = if enabled { 1 } else { 0 };
}

fn toggle_channel_enabled(score: &mut i64[], channel: i64) {
    let current: bool = score |> channel_enabled(channel);
    score |> set_channel_enabled(channel, !current);
}

fn note_fx_effective(score: &i64[], channel: i64, step: i64) -> i64 {
    let raw: i64 = score |> note_fx_raw(channel, step);
    if raw > NOTE_FX_INHERIT {
        ret raw - 1
    }
    score |> channel_fx(channel)
}

fn note_fx_custom(score: &i64[], channel: i64, step: i64) -> bool {
    score |> note_fx_raw(channel, step) > NOTE_FX_INHERIT
}

fn toggle_note_fx(score: &mut i64[], channel: i64, step: i64, bit: i64) {
    let effective: i64 = score |> note_fx_effective(channel, step);
    score |> set_step_fx_bit(channel, step, bit, effective & bit == 0);
}

fn apply_target_fx(score: &mut i64[], w: &World, channel: i64, bit: i64) {
    let add: bool = score |> target_fx_state(w, channel, bit) != 2;
    if w.editor_sel_on {
        var col: i64 = w |> sel_col_lo();
        while col <= w |> sel_col_hi() {
            if w |> selected_step_has_note(score, channel, col) {
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                score |> set_step_fx_bit(channel, step, bit, add);
            }
            col += 1;
        }
        ret;
    }
    if w |> cursor_cell_has_note(score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        score |> set_step_fx_bit(channel, cursor_step, bit, add);
    }
}

fn reset_target_fx(score: &mut i64[], w: &World, channel: i64) {
    if w.editor_sel_on {
        var col: i64 = w |> sel_col_lo();
        while col <= w |> sel_col_hi() {
            if w |> selected_step_has_note(score, channel, col) {
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                score |> reset_note_fx(channel, step);
            }
            col += 1;
        }
        ret;
    }
    if w |> cursor_cell_has_note(score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        score |> reset_note_fx(channel, cursor_step);
    }
}

fn delete_selection(score: &mut i64[], w: &mut World, channel: i64) {
    if !w.editor_sel_on { ret }
    let {section_first: i64 = w.editor_section * STEPS_PER_SECTION};
    let {
        col_lo: i64 = sel_col_lo(w),
        col_hi: i64 = sel_col_hi(w),
        row_lo: i64 = sel_row_lo(w),
        row_hi: i64 = sel_row_hi(w)
    };
    var col: i64 = col_lo;
    while col <= col_hi {
        if w |> selected_step_has_note(score, channel, col) {
            let step: i64 = section_first + col;
            if channel == CH_DRUMS {
                var {code: i64 = score |> note_at(channel, step), row: i64 = row_lo};
                while row <= row_hi {
                    let bit: i64 = row |> drum_bit();
                    code &= 0 - 1 - bit;
                    row += 1;
                }
                score |> set_note(channel, step, code);
            } else {
                score |> set_note(channel, step, NOTE_REST);
                score |> set_note_length(channel, step, 1);
                score |> set_note_fx_raw(channel, step, NOTE_FX_INHERIT);
            }
        }
        col += 1;
    }
    w.editor_sel_on = false;
    w.editor_sel_dragging = false;
}

fn delete_note(score: &mut i64[], channel: i64, step: i64, row: i64) {
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret }
    if channel == CH_DRUMS {
        var code: i64 = score |> note_at(channel, step);
        let bit: i64 = row |> drum_bit();
        code &= 0 - 1 - bit;
        score |> set_note(channel, step, code);
        ret;
    }
    score |> set_note(channel, step, NOTE_REST);
    score |> set_note_length(channel, step, 1);
    score |> set_note_fx_raw(channel, step, NOTE_FX_INHERIT);
}

fn ensure_history(w: &mut World, score: &i64[]) {
    if w.editor_hist_count > 0 { ret }
    var i: i64 = 0;
    while i < EDITOR_SCORE_SIZE {
        if i < *score |> len() {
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
    w |> ensure_history(score);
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
        if j < *score |> len() {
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
    w |> ensure_history(score);
    if w.editor_hist_pos <= 0 { ret false }
    w.editor_hist_pos -= 1;
    var i: i64 = 0;
    while i < EDITOR_SCORE_SIZE {
        if i < *score |> len() {
            (*score)[i] = w.editor_hist[w.editor_hist_pos * EDITOR_SCORE_SIZE + i]
        }
        i += 1;
    }
    true
}

fn redo_history(w: &mut World, score: &mut i64[]) -> bool {
    w |> ensure_history(score);
    if w.editor_hist_pos >= w.editor_hist_count - 1 { ret false }
    w.editor_hist_pos += 1;
    var i: i64 = 0;
    while i < EDITOR_SCORE_SIZE {
        if i < *score |> len() {
            (*score)[i] = w.editor_hist[w.editor_hist_pos * EDITOR_SCORE_SIZE + i]
        }
        i += 1;
    }
    true
}

fn move_selection(score: &mut i64[], w: &mut World, channel: i64, row_delta: i64) -> bool {
    if !w.editor_sel_on { ret false }
    let {
        col_lo: i64 = sel_col_lo(w),
        col_hi: i64 = sel_col_hi(w),
        row_lo: i64 = sel_row_lo(w),
        row_hi: i64 = sel_row_hi(w)
    };
    let {new_row_lo: i64 = row_lo + row_delta, new_row_hi: i64 = row_hi + row_delta};
    if channel == CH_DRUMS {
        if new_row_lo < 0 || new_row_hi > 2 { ret false }
    } else {
        if new_row_lo < 0 || new_row_hi > EDITOR_ROWS - 1 { ret false }
    }
    // guard pitched notes at boundary already by row bounds.
    let {section_first: i64 = w.editor_section * STEPS_PER_SECTION};
    if channel == CH_DRUMS {
        var {mask: i64 = 0, row: i64 = row_lo};
        while row <= row_hi {
            mask |= row |> drum_bit();
            row += 1;
        }
        var col: i64 = col_lo;
        while col <= col_hi {
            if w |> selected_step_has_note(score, channel, col) {
                let {
                    drum_step: i64 = section_first + col,
                    code: i64 = score |> note_at(channel, drum_step),
                    bits: i64 = code & mask
                };
                var shifted: i64 = bits;
                if row_delta < 0 { shifted = bits / 2 } else { shifted = bits * 2 }
                let new_code: i64 = code & 0 - 1 - mask | shifted;
                score |> set_note(channel, drum_step, new_code);
            }
            col += 1;
        }
    } else {
        let pitch_delta: i64 = 0 - row_delta;
        var col2: i64 = col_lo;
        while col2 <= col_hi {
            if w |> selected_step_has_note(score, channel, col2) {
                let {
                    pitch_step: i64 = section_first + col2,
                    value: i64 = score |> note_at(channel, pitch_step)
                };
                score |> set_note(channel, pitch_step, value + pitch_delta);
            }
            col2 += 1;
        }
    }
    w.editor_sel_row0 += row_delta;
    w.editor_sel_row1 += row_delta;
    true
}

fn copy_selection(score: &i64[], w: &mut World, channel: i64) -> bool {
    if !w.editor_sel_on { ret false }
    let {
        col_lo: i64 = sel_col_lo(w),
        col_hi: i64 = sel_col_hi(w),
        row_lo: i64 = sel_row_lo(w),
        row_hi: i64 = sel_row_hi(w),
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var clear_index: i64 = 0;
    while clear_index < 16 * 49 {
        w.editor_clip_code[clear_index] = NOTE_REST;
        w.editor_clip_len[clear_index] = 1;
        w.editor_clip_fx[clear_index] = NOTE_FX_INHERIT;
        clear_index += 1;
    }
    w.editor_clip_on = true;
    w.editor_clip_drum = channel == CH_DRUMS;
    let {
        clip_w: i64 = col_hi - col_lo + 1,
        clip_h: i64 = row_hi - row_lo + 1
    };
    w.editor_clip_w = clip_w;
    w.editor_clip_h = clip_h;
    var {col: i64 = col_lo, copied: i64 = 0};
    while col <= col_hi {
        let step: i64 = section_first + col;
        if step >= 0 && step < steps {
            let c: i64 = col - col_lo;
            if channel == CH_DRUMS {
                let code: i64 = score |> note_at(channel, step);
                var dr: i64 = 0;
                while dr < clip_h {
                    let abs_row: i64 = row_lo + dr;
                    if abs_row >= 0 && abs_row < EDITOR_DRUM_ROWS {
                        let bit: i64 = abs_row |> drum_bit();
                        if code & bit != 0 {
                            w.editor_clip_code[c * clip_h + dr] = 1;
                            copied += 1;
                        }
                    }
                    dr += 1;
                }
            } else {
                let value: i64 = score |> note_at(channel, step);
                if value != NOTE_REST {
                    let note_row: i64 = EDITOR_HIGH_PITCH - value;
                    let rel_row: i64 = note_row - row_lo;
                    if note_row >= row_lo && note_row <= row_hi && rel_row >= 0 && rel_row < clip_h {
                        let idx: i64 = c * clip_h + rel_row;
                        w.editor_clip_code[idx] = value;
                        w.editor_clip_len[idx] = score |> note_length(channel, step);
                        w.editor_clip_fx[idx] = score |> note_fx_raw(channel, step);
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
                                let bit: i64 = target_row |> drum_bit();
                                let code: i64 = score |> note_at(channel, step);
                                score |> set_note(channel, step, code | bit);
                                changed = true;
                            }
                        }
                        dr += 1;
                    }
                } else {
                    var pr: i64 = 0;
                    while pr < clip_h {
                        let idx: i64 = c * clip_h + pr;
                        let value: i64 = w.editor_clip_code[idx];
                        if value != NOTE_REST {
                            score |> set_note(channel, step, value);
                            score |> set_note_length(channel, step, w.editor_clip_len[idx]);
                            score |> set_note_fx_raw(channel, step, w.editor_clip_fx[idx]);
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
    score |> set_note_fx_raw(channel, step, NOTE_FX_INHERIT);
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
    if !is_pitched(channel) {
        ret false
    }
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps {
        ret false
    }
    let current: i64 = score |> note_at(channel, step);
    var next: i64 = pitch;
    if current == pitch {
        next = NOTE_REST
    }
    if current == NOTE_REST && next != NOTE_REST {
        score |> set_note_length(channel, step, 1);
        score |> set_note_fx_raw(channel, step, NOTE_FX_INHERIT);
    }
    score |> set_note(channel, step, next);
    true
}

fn toggle_drum_bit(score: &mut i64[], channel: i64, step: i64, row: i64) -> bool {
    if channel != CH_DRUMS {
        ret false
    }
    let {steps: i64 = (*score)[SCORE_STEPS], bit: i64 = row |> drum_bit()};
    if step < 0 || step >= steps || bit == 0 {
        ret false
    }
    let current: i64 = score |> note_at(channel, step);
    var next: i64 = current | bit;
    if current & bit != 0 {
        next = current & 0 - 1 - bit
    }
    score |> set_note(channel, step, next);
    true
}

fn clear_section(score: &mut i64[], channel: i64, section: i64) {
    if section < 0 || section >= EDITOR_SECTIONS {
        ret
    }
    let first: i64 = section * STEPS_PER_SECTION;
    var offset: i64 = 0;
    while offset < STEPS_PER_SECTION {
        let step: i64 = first + offset;
        if channel == CH_DRUMS {
            score |> set_note(channel, step, 0);
        } else {
            score |> set_note(channel, step, NOTE_REST);
            score |> set_note_length(channel, step, 1);
        }
        score |> set_note_fx_raw(channel, step, NOTE_FX_INHERIT);
        offset += 1;
    }
}

fn pitch_label(pitch: i64) -> &str {
    match pitch {
        -24 => "A2",
        -12 => "A3",
        0 => "A4",
        12 => "A5",
        24 => "A6",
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

fn sel_col_lo(w: &World) -> i64 {
    w.editor_sel_col0 |> min_i64(w.editor_sel_col1)
}
fn sel_col_hi(w: &World) -> i64 {
    w.editor_sel_col0 |> max_i64(w.editor_sel_col1)
}
fn sel_row_lo(w: &World) -> i64 {
    w.editor_sel_row0 |> min_i64(w.editor_sel_row1)
}
fn sel_row_hi(w: &World) -> i64 {
    w.editor_sel_row0 |> max_i64(w.editor_sel_row1)
}

fn cell_in_selection(w: &World, col: i64, row: i64) -> bool {
    if !w.editor_sel_on { ret false }
    col >= w |> sel_col_lo() && col <= w |> sel_col_hi() && row >= w |> sel_row_lo() && row <= w |> sel_row_hi()
}

fn cursor_cell_has_note(w: &World, score: &i64[], channel: i64) -> bool {
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        step: i64 = section_first + w.editor_col
    };
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        let code: i64 = score |> note_at(channel, step);
        ret code & (w.editor_row |> drum_bit()) != 0;
    }
    score |> note_at(channel, step) == EDITOR_HIGH_PITCH - w.editor_row
}

fn selected_step_has_note(w: &World, score: &i64[], channel: i64, col: i64) -> bool {
    if !w.editor_sel_on { ret false }
    if col < sel_col_lo(w) || col > sel_col_hi(w) { ret false }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        step: i64 = section_first + col
    };
    let steps: i64 = (*score)[SCORE_STEPS];
    if step < 0 || step >= steps { ret false }
    if channel == CH_DRUMS {
        let code: i64 = score |> note_at(channel, step);
        var row: i64 = w |> sel_row_lo();
        while row <= w |> sel_row_hi() {
            let bit: i64 = row |> drum_bit();
            if code & bit != 0 { ret true }
            row += 1;
        }
        ret false;
    }
    let value: i64 = score |> note_at(channel, step);
    if value == NOTE_REST { ret false }
    let note_row: i64 = EDITOR_HIGH_PITCH - value;
    note_row >= w |> sel_row_lo() && note_row <= w |> sel_row_hi()
}

fn selection_note_count(w: &World, score: &i64[], channel: i64) -> i64 {
    if !w.editor_sel_on { ret 0 }
    var {count: i64 = 0, col: i64 = w |> sel_col_lo()};
    while col <= w |> sel_col_hi() {
        if w |> selected_step_has_note(score, channel, col) {
            count += 1
        }
        col += 1;
    }
    count
}

fn target_has_notes(w: &World, score: &i64[], channel: i64) -> bool {
    if w.editor_sel_on {
        ret w |> selection_note_count(score, channel) > 0
    }
    w |> cursor_cell_has_note(score, channel)
}

fn target_fx_state(score: &i64[], w: &World, channel: i64, bit: i64) -> i64 {
    if w.editor_sel_on {
        var {total: i64 = 0, with: i64 = 0, col: i64 = w |> sel_col_lo()};
        while col <= w |> sel_col_hi() {
            if w |> selected_step_has_note(score, channel, col) {
                total += 1;
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                if score |> note_fx_effective(channel, step) & bit != 0 {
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
    if w |> cursor_cell_has_note(score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        if score |> note_fx_effective(channel, cursor_step) & bit != 0 { ret 2 }
    }
    0
}

fn target_fx_default_all(score: &i64[], w: &World, channel: i64) -> bool {
    if w.editor_sel_on {
        var {total: i64 = 0, all_default: bool = true, col: i64 = w |> sel_col_lo()};
        while col <= w |> sel_col_hi() {
            if w |> selected_step_has_note(score, channel, col) {
                total += 1;
                let step: i64 = w.editor_section * STEPS_PER_SECTION + col;
                if score |> note_fx_custom(channel, step) {
                    all_default = false
                }
            }
            col += 1;
        }
        if total == 0 { ret false }
        ret all_default;
    }
    if w |> cursor_cell_has_note(score, channel) {
        let cursor_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
        ret !(score |> note_fx_custom(channel, cursor_step));
    }
    false
}

fn set_step_fx_bit(score: &mut i64[], channel: i64, step: i64, bit: i64, on: bool) {
    let {raw: i64 = score |> note_fx_raw(channel, step), ch_fx: i64 = score |> channel_fx(channel)};
    var mask: i64 = if raw > NOTE_FX_INHERIT { raw - 1 } else { ch_fx };
    if on {
        mask |= bit
    } else {
        mask &= 0 - 1 - bit
    }
    let stored: i64 = if mask == ch_fx { NOTE_FX_INHERIT } else { mask + 1 };
    score |> set_note_fx_raw(channel, step, stored);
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
        app.line(x + 1, y + 2, x + 3, y + 1, color);
        app.line(x + 1, y + 2, x + 3, y + 3, color);
        app.line(x + 3, y + 1, x + 5, y + 1, color);
        app.line(x + 5, y + 1, x + 6, y + 3, color);
        app.line(x + 6, y + 3, x + 5, y + 5, color);
        app.line(x + 5, y + 5, x + 2, y + 5, color);
        ret;
    }
    if icon == ICON_REDO {
        app.line(x + 6, y + 2, x + 4, y + 1, color);
        app.line(x + 6, y + 2, x + 4, y + 3, color);
        app.line(x + 4, y + 1, x + 2, y + 1, color);
        app.line(x + 2, y + 1, x + 1, y + 3, color);
        app.line(x + 1, y + 3, x + 2, y + 5, color);
        app.line(x + 2, y + 5, x + 5, y + 5, color);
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
        app.fill_rect(x + 1, y + 1, 5, 1, color);
        app.fill_rect(x + 3, y, 1, 1, color);
        app.line(x + 2, y + 2, x + 2, y + 5, color);
        app.line(x + 4, y + 2, x + 4, y + 5, color);
        app.line(x + 2, y + 5, x + 4, y + 5, color);
        ret;
    }
    if icon == ICON_UP {
        app.fill_rect(x + 3, y, 1, 1, color);
        app.fill_rect(x + 2, y + 1, 3, 1, color);
        app.fill_rect(x + 1, y + 2, 5, 1, color);
        app.fill_rect(x + 3, y + 2, 1, 5, color);
        ret;
    }
    if icon == ICON_DOWN {
        app.fill_rect(x + 3, y, 1, 5, color);
        app.fill_rect(x + 1, y + 4, 5, 1, color);
        app.fill_rect(x + 2, y + 5, 3, 1, color);
        app.fill_rect(x + 3, y + 6, 1, 1, color);
        ret;
    }
    if icon == ICON_DEL {
        app.line(x + 1, y + 1, x + 5, y + 5, color);
        app.line(x + 5, y + 1, x + 1, y + 5, color);
        ret;
    }
    if icon == ICON_COPY {
        app.rect(x, y, 4, 5, color);
        app.rect(x + 2, y + 2, 4, 5, color);
        ret;
    }
    if icon == ICON_CUT {
        app.circle(x + 2, y + 1, 1, color);
        app.circle(x + 2, y + 5, 1, color);
        app.line(x + 3, y + 2, x + 6, y + 5, color);
        app.line(x + 3, y + 4, x + 6, y + 1, color);
        ret;
    }
    app.rect(x + 1, y, 5, 7, color);
    app.fill_rect(x + 2, y + 2, 3, 4, color);
}

fn draw_chip(app: &mut App, box: ChipBox, label: &str, active: bool, color: u32) -> bool {
    app |> draw_chip_state(box, label, if active { 2 } else { 0 }, color)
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
    var {face: u32 = 16 |> rgb(24, 44), edge: u32 = 62 |> rgb(84, 122)};
    if state == 2 {
        face = color |> mix(8 |> rgb(10, 18), 0.45);
        edge = color;
    } else if state == 1 {
        face = color |> mix(230 |> rgb(240, 250), 0.45);
        edge = color |> mix(255 |> rgb(255, 255), 0.65);
    } else if hot {
        face = 30 |> rgb(46, 78);
        edge = 180 |> rgb(220, 240);
    }
    app.{
        x |> fill_rect(y, width, height, face),
        x |> rect(y, width, height, edge),
    }
    let text_color: u32 = if state > 0 { rgb(250, 255) <| 240 } else { rgb(200, 216) <| 230 };
    let total_width: i64 = 7 + 3 + text_width(label, 1);
    let start_x: i64 = x + (width - total_width) / 2;
    app |> draw_icon(start_x, y + height / 2 - 3, icon, text_color);
    app.{
        1 |> text_size(),
        (start_x + 10) |> text(y + height / 2 - 4, label, text_color),
    }
    hot && app.input.clicked
}

fn draw_chip_state(app: &mut App, box: ChipBox, label: &str, state: i64, color: u32) -> bool {
    let {x: i64 = box.x, y: i64 = box.y, width: i64 = box.width, height: i64 = box.height};
    let hot: bool = app.hovered(x, y, width, height);
    var {face: u32 = 16 |> rgb(24, 44), edge: u32 = 62 |> rgb(84, 122)};
    if state == 2 {
        face = color |> mix(8 |> rgb(10, 18), 0.45);
        edge = color;
    } else if state == 1 {
        face = color |> mix(230 |> rgb(240, 250), 0.45);
        edge = color |> mix(255 |> rgb(255, 255), 0.65);
    } else if hot {
        face = 30 |> rgb(46, 78);
        edge = 180 |> rgb(220, 240);
    }
    app.{
        x |> fill_rect(y, width, height, face),
        x |> rect(y, width, height, edge),
        1 |> text_size(),
    }
    app.text_centered(x + width / 2,
        y + height / 2 - 4,
        label,
        if state > 0 { rgb(250, 255) <| 240 } else { rgb(200, 216) <| 230 });
    hot && app.input.clicked
}

fn adjust_note_length(score: &mut i64[], channel: i64, step: i64, delta: i64) -> bool {
    let steps: i64 = (*score)[SCORE_STEPS];
    if !is_pitched(channel) || step < 0 || step >= steps {
        ret false
    }
    if score |> note_at(channel, step) == NOTE_REST {
        ret false
    }
    let {current: i64 = score |> note_length(channel, step), next: i64 = current + delta};
    if next < 1 || next > MAX_NOTE_LEN {
        ret false
    }
    score |> set_note_length(channel, step, next);
    true
}

fn draw_pitch_grid(app: &mut App, w: &World, score: &i64[], channel: i64, color: u32) {
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var grid_row: i64 = 0;
    while grid_row < EDITOR_ROWS {
        let {
            row_pitch: i64 = EDITOR_HIGH_PITCH - grid_row,
            octave_mark: bool = row_pitch % 12 == 0,
            row_y: i64 = EDITOR_GRID_Y + grid_row * EDITOR_CELL_H,
            band_color: u32 = if octave_mark { rgb(20, 32) <| 28 } else if grid_row % 2 == 0 { rgb(13, 22) <| 18 } else { rgb(10, 18) <| 14 }
        };
        app.fill_rect(EDITOR_GRID_X, row_y, EDITOR_CELL_W * 16, EDITOR_CELL_H - 1, band_color);
        if octave_mark {
            app.{
                1 |> text_size(),
                EDITOR_GRID_X - 30 |> text(row_y, row_pitch |> pitch_label(), 160 |> rgb(160, 190)),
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
                cursor_here: bool = w.editor_grid_focus && !w.editor_sel_on && w.editor_col == grid_col && w.editor_row == grid_row
            };
            if has_step && cell_value == row_pitch {
                app.fill_rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, color);
                var held: i64 = score |> note_length(channel, cell_step);
                if held > 16 - grid_col {
                    held = 16 - grid_col
                }
                app.fill_rect(cell_x,
                    row_y + EDITOR_CELL_H - 3,
                    held * EDITOR_CELL_W,
                    2,
                    color |> mix(255 |> rgb(250, 255), 0.55));
                if score |> note_fx_custom(channel, cell_step) {
                    app.fill_rect(cell_x + EDITOR_CELL_W - 5, row_y + 1, 5, 3, 255 |> rgb(250, 255));
                }
            } else if cell_hot {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, 220 |> rgb(180, 210));
            }
            if cursor_here {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_CELL_H, 230 |> rgb(250, 252));
            }
            if grid_col % 4 == 0 {
                app.fill_rect(cell_x, row_y, 1, EDITOR_CELL_H - 1, 110 |> rgb(70, 90));
            }
            grid_col += 1;
        }
        grid_row += 1;
    }
    if w.editor_sel_on {
        let {
            x0: i64 = EDITOR_GRID_X + sel_col_lo(w) * EDITOR_CELL_W,
            y0: i64 = EDITOR_GRID_Y + sel_row_lo(w) * EDITOR_CELL_H,
            rw: i64 = (sel_col_hi(w) - sel_col_lo(w) + 1) * EDITOR_CELL_W,
            rh: i64 = (sel_row_hi(w) - sel_row_lo(w) + 1) * EDITOR_CELL_H
        };
        app.rect(x0, y0, rw, rh, 230 |> rgb(250, 252));
    }
}

fn draw_drum_grid(app: &mut App, w: &World, score: &i64[], channel: i64, color: u32) {
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        steps: i64 = (*score)[SCORE_STEPS]
    };
    var row: i64 = 0;
    while row < EDITOR_DRUM_ROWS {
        let {
            bit: i64 = row |> drum_bit(),
            row_y: i64 = EDITOR_GRID_Y + row * EDITOR_DRUM_H,
            band_color: u32 = if row % 2 == 0 { rgb(15, 26) <| 22 } else { rgb(11, 20) <| 17 }
        };
        app.fill_rect(EDITOR_GRID_X, row_y, EDITOR_CELL_W * 16, EDITOR_DRUM_H - 2, band_color);
        app.{
            1 |> text_size(),
            44 |> text(row_y + 8, row |> drum_name(), 190 |> rgb(160, 190)),
        }
        var col: i64 = 0;
        while col < 16 {
            let {
                cell_step: i64 = section_first + col,
                has_step: bool = cell_step < steps,
                code: i64 = if has_step { note_at(score, channel, cell_step) } else { 0 },
                cell_x: i64 = EDITOR_GRID_X + col * EDITOR_CELL_W,
                active: bool = has_step && code & bit != 0,
                cell_hot: bool = has_step && app.hovered(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_H),
                cursor_here: bool = w.editor_grid_focus && !w.editor_sel_on && w.editor_col == col && w.editor_row == row
            };
            if active {
                app.fill_rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_H, color);
                if score |> note_fx_custom(channel, cell_step) {
                    app.fill_rect(cell_x + EDITOR_CELL_W - 5, row_y + 3, 5, 3, 255 |> rgb(250, 255));
                }
            } else if cell_hot {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_H, 220 |> rgb(180, 210));
            }
            if cursor_here {
                app.rect(cell_x, row_y, EDITOR_CELL_W, EDITOR_DRUM_H, 230 |> rgb(250, 252));
            }
            if col % 4 == 0 {
                app.fill_rect(cell_x, row_y, 1, EDITOR_DRUM_H - 2, 110 |> rgb(70, 90));
            }
            col += 1;
        }
        row += 1;
    }
    if w.editor_sel_on {
        let {
            x0: i64 = EDITOR_GRID_X + sel_col_lo(w) * EDITOR_CELL_W,
            y0: i64 = EDITOR_GRID_Y + sel_row_lo(w) * EDITOR_DRUM_H,
            rw: i64 = (sel_col_hi(w) - sel_col_lo(w) + 1) * EDITOR_CELL_W,
            rh: i64 = (sel_row_hi(w) - sel_row_lo(w) + 1) * EDITOR_DRUM_H
        };
        app.rect(x0, y0, rw, rh, 230 |> rgb(250, 252));
    }
}

fn solo_channel(w: &mut World, score: &mut i64[], channel: i64) {
    if w.editor_solo_active && w.editor_solo_channel == channel {
        var ch: i64 = 0;
        while ch < EDITOR_CHANNELS {
            let bit: i64 = 1 << ch;
            if w.editor_saved_enabled_mask & bit != 0 {
                score |> set_channel_enabled(ch, true);
            } else {
                score |> set_channel_enabled(ch, false);
            }
            ch += 1;
        }
        w.editor_solo_active = false;
        w.editor_solo_channel = -1;
        ret;
    }
    var {mask: i64 = 0, ch2: i64 = 0};
    while ch2 < EDITOR_CHANNELS {
        if score |> channel_enabled(ch2) {
            mask |= 1 << ch2
        }
        ch2 += 1;
    }
    w.editor_saved_enabled_mask = mask;
    var ch3: i64 = 0;
    while ch3 < EDITOR_CHANNELS {
        score |> set_channel_enabled(ch3, ch3 == channel);
        ch3 += 1;
    }
    w.editor_solo_active = true;
    w.editor_solo_channel = channel;
}

fn draw_music_editor_body(app: &mut App, w: &mut World, score: &mut i64[]) {
    let {
        track_color_now: u32 = w.editor_track |> track_color(),
        channel: i64 = w.editor_layer,
        channel_color_now: u32 = channel |> channel_color(),
        steps: i64 = (*score)[SCORE_STEPS]
    };
    w |> ensure_history(score);
    // Undo/redo hotkeys.
    if app.just_pressed(ACTION_UNDO) {
        if w |> undo_history(score) { audio::sfx(app, audio::UI_MOVE); }
    }
    if app.just_pressed(ACTION_REDO) {
        if w |> redo_history(score) { audio::sfx(app, audio::UI_MOVE); }
    }
    // Copy, cut and paste of the selected region.
    if app.input.ctrl_down && app.just_pressed(ACTION_COPY) && w.editor_sel_on {
        if score |> copy_selection(w, channel) {
            audio::sfx(app, audio::UI_CLICK);
        }
    }
    if app.input.ctrl_down && app.just_pressed(ACTION_CUT) && w.editor_sel_on {
        if score |> copy_selection(w, channel) {
            score |> delete_selection(w, channel);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_BACK);
        }
    }
    if app.input.ctrl_down && app.just_pressed(ACTION_AKIMBO) {
        if score |> paste_clipboard(w, channel) {
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    // Ctrl/Shift + Up/Down moves the selected notes by an octave or a semitone.
    if w.editor_sel_on && (app.input.ctrl_down || app.input.shift_down) {
        let {
            sel_go_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
            sel_go_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN)
        };
        if sel_go_up || sel_go_down {
            let step_rows: i64 = if app.input.ctrl_down && channel != CH_DRUMS { 12 } else { 1 };
            let row_delta: i64 = if sel_go_up { 0 - step_rows } else { step_rows };
            if score |> move_selection(w, channel, row_delta) {
                w |> commit_edit(score);
                audio::sfx(app, audio::UI_MOVE);
            }
        }
    }
    // Delete removes the note or notes under the cursor/selection.
    if app.just_pressed(ACTION_DELETE) {
        if w.editor_sel_on {
            score |> delete_selection(w, channel);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_BACK);
        } else {
            let del_step: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
            score |> delete_note(channel, del_step, w.editor_row);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_BACK);
        }
    }
    // Space (re)starts playback from the cursor, or stops it.
    if app.just_pressed(ACTION_SPACE) {
        if w.editor_playing {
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
            w.editor_play_start = app.time - space_start_step as f64 * step_seconds_space;
            audio::{
                editor_music_from(app, w.editor_track, space_start_step),
                sfx(app, audio::UI_MENU_START),
            }
        }
    }
    var play_step: i64 = -1;
    if w.editor_playing && steps > 0 {
        let {step_us: i64 = (*score)[SCORE_STEP_US], old_section: i64 = w.editor_section};
        var step_seconds: f64 = (step_us as f64) / 1000000.0;
        if step_seconds <= 0.001 {
            step_seconds = 0.2
        }
        var elapsed: f64 = app.time - w.editor_play_start;
        if elapsed < 0.0 {
            elapsed = 0.0
        }
        play_step = ((elapsed / step_seconds) as i64) % steps;
        w.editor_section = play_step / STEPS_PER_SECTION;
        if w.editor_section < 0 {
            w.editor_section = 0
        }
        if w.editor_section >= EDITOR_SECTIONS {
            w.editor_section = EDITOR_SECTIONS - 1
        }
        if w.editor_section != old_section {
            w.editor_sel_on = false;
            w.editor_sel_dragging = false;
        }
    }
    let {
        section_first: i64 = w.editor_section * STEPS_PER_SECTION,
        grid_height: i64 = if channel == CH_DRUMS { EDITOR_DRUM_ROWS * EDITOR_DRUM_H } else { EDITOR_ROWS * EDITOR_CELL_H }
    };
    // Clicking any control outside the grid removes the cursor focus.
    if app.input.clicked {
        let {
            click_mx: i64 = app.input.mouse_x,
            click_my: i64 = app.input.mouse_y,
            click_in_grid: bool = click_mx >= EDITOR_GRID_X && click_mx < EDITOR_GRID_X + 16 * EDITOR_CELL_W && click_my >= EDITOR_GRID_Y && click_my < EDITOR_GRID_Y + grid_height
        };
        if !click_in_grid {
            w.editor_grid_focus = false;
        }
    }

    app.{
        fill_rect(0, 0, WIDTH, HEIGHT, rgb(7, 10, 24)),
        2 |> text_size(),
        44 |> text(18, "MUSIC EDITOR", 255 |> rgb(228, 236)),
        1 |> text_size(),
        44 |> text(38, "TRACKER - FOLLOWS THE PLAYHEAD - NOTES, LENGTHS, BPM, CHANNELS, INSTRUMENTS, FX", 205 |> rgb(140, 168)),
    }

    // Transport control bar (FL Studio-like).
    let bpm_now: i64 = score |> score_bpm();
    app.{
        1 |> text_size(),
        44 |> text(64, "BPM", 205 |> rgb(140, 168)),
    }
    if app |> draw_chip(74 |> make_box(58, 28, 26), "-", false, track_color_now) {
        score |> set_bpm(bpm_now - 1);
        w |> commit_edit(score);
        audio::sfx(app, audio::UI_MOVE);
    }
    app.number(108, 60, bpm_now, track_color_now, 3);
    if app |> draw_chip(165 |> make_box(58, 28, 26), "+", false, track_color_now) {
        score |> set_bpm(bpm_now + 1);
        w |> commit_edit(score);
        audio::sfx(app, audio::UI_MOVE);
    }
    // START: play from the beginning.
    if app |> draw_chip_icon(210 |> make_box(58, 62, 26), ICON_START, "START", track_color_now) {
        w.editor_playing = true;
        w.editor_play_start = app.time;
        w.editor_section = 0;
        audio::{
            editor_music_from(app, w.editor_track, 0),
            sfx(app, audio::UI_MENU_START),
        }
    }
    // PLAY/STOP.
    if app |> draw_chip_icon(280 |> make_box(58, 62, 26),
        if w.editor_playing { ICON_STOP + 32 } else { ICON_PLAY },
        if w.editor_playing { "STOP" } else { "PLAY" },
        track_color_now) {
        if w.editor_playing {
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
            w.editor_play_start = app.time - play_start_step as f64 * play_step_seconds;
            audio::editor_music_from(app, w.editor_track, play_start_step);
        }
        audio::sfx(app, audio::UI_MENU_START);
    }
    // UNDO/REDO.
    if app |> draw_chip_icon(350 |> make_box(58, 58, 26), ICON_UNDO, "UNDO", track_color_now) {
        if w |> undo_history(score) { audio::sfx(app, audio::UI_MOVE); }
    }
    if app |> draw_chip_icon(416 |> make_box(58, 58, 26), ICON_REDO, "REDO", track_color_now) {
        if w |> redo_history(score) { audio::sfx(app, audio::UI_MOVE); }
    }
    // Mute button for selected channel.
    let channel_on: bool = score |> channel_enabled(channel);
    if app |> draw_chip_icon(486 |> make_box(58, 82, 26),
        if channel_on { ICON_MUTE + 32 } else { ICON_UNMUTE },
        if channel_on { "MUTE" } else { "UNMUTE" },
        channel_color_now) {
        if w.editor_solo_active && channel == w.editor_solo_channel && channel_on {
            // Deactivate solo first so the other channels keep their state.
            w |> solo_channel(score, channel);
        }
        score |> toggle_channel_enabled(channel);
        w |> commit_edit(score);
        audio::sfx(app, audio::UI_CLICK);
    }
    if app |> draw_chip_icon(576 |> make_box(58, 80, 26), ICON_CLEAR, "CLEAR", channel_color_now) {
        score |> clear_section(channel, w.editor_section);
        w.editor_sel_on = false;
        w.editor_sel_dragging = false;
        w |> commit_edit(score);
        audio::sfx(app, audio::UI_BACK);
    }

    // Channel chips.
    var channel_index: i64 = 0;
    while channel_index < EDITOR_CHANNELS {
        let {chan_x: i64 = 44 + channel_index * 100, chan_y: i64 = 88};
        if app |> draw_chip(chan_x |> make_box(chan_y, 92, 26),
            channel_index |> channel_name(),
            w.editor_layer == channel_index,
            channel_index |> channel_color()) {
            let now_time: f64 = app.time;
            if w.editor_last_channel == channel_index && now_time - w.editor_last_channel_time < 0.35 {
                // double click -> solo this channel
                w |> solo_channel(score, channel_index);
                w |> commit_edit(score);
                w.editor_last_channel = -1;
                audio::sfx(app, audio::UI_CLICK);
            } else {
                w.editor_layer = channel_index;
                if w.editor_layer == CH_DRUMS && w.editor_row >= EDITOR_DRUM_ROWS {
                    w.editor_row = 0
                }
                w.editor_sel_on = false;
                w.editor_sel_dragging = false;
                audio::sfx(app, audio::UI_MOVE);
            }
            w.editor_last_channel = channel_index;
            w.editor_last_channel_time = now_time;
        }
        channel_index += 1;
    }
    // Section selector: previous/next chips and number chips.
    if app |> draw_chip(44 |> make_box(118, 34, 26), "<", false, channel_color_now) {
        w.editor_section = (w.editor_section + EDITOR_SECTIONS - 1) % EDITOR_SECTIONS;
        audio::sfx(app, audio::UI_MOVE);
    }
    var section_index: i64 = 0;
    while section_index < EDITOR_SECTIONS {
        let {
            sx: i64 = 84 + section_index * 22,
            section_active: bool = w.editor_section == section_index,
            section_hot: bool = app.hovered(sx, 118, 20, 26)
        };
        var {face: u32 = 14 |> rgb(20, 38), edge: u32 = 46 |> rgb(62, 92)};
        if section_active {
            face = track_color_now |> mix(8 |> rgb(10, 18), 0.5);
            edge = track_color_now;
        } else if section_hot {
            face = 28 |> rgb(44, 76);
            edge = 160 |> rgb(210, 232);
        }
        app.{
            sx |> fill_rect(118, 20, 26, face),
            sx |> rect(118, 20, 26, edge),
            1 |> text_size(),
        }
        let number_value: i64 = section_index + 1;
        app.number(sx + (20 - (number_value |> number_width(1))) / 2,
            128,
            number_value,
            if section_active { rgb(250, 255) <| 240 } else { rgb(150, 175) <| 210 },
            1);
        if section_hot && app.input.clicked {
            w.editor_section = section_index;
            w.editor_sel_on = false;
            w.editor_sel_dragging = false;
            audio::sfx(app, audio::UI_MOVE);
        }
        section_index += 1;
    }
    if app |> draw_chip(436 |> make_box(118, 34, 26), ">", false, channel_color_now) {
        w.editor_section = (w.editor_section + 1) % EDITOR_SECTIONS;
        audio::sfx(app, audio::UI_MOVE);
    }
    app.{
        1 |> text_size(),
        572 |> text(128, "SEC", 205 |> rgb(140, 168)),
    }
    app.number(602, 128, w.editor_section + 1, 255 |> rgb(240, 250), 1);

    // Instrument (wave) chips for the selected channel.
    app.{
        1 |> text_size(),
        44 |> text(155, "INST", 205 |> rgb(140, 168)),
    }
    var wave_index: i64 = 0;
    while wave_index < EDITOR_WAVES {
        if app |> draw_chip(90 + wave_index * 74 |> make_box(148, 68, 22),
            wave_index |> wave_name(),
            score |> channel_wave(channel) == wave_index,
            channel_color_now) {
            score |> set_channel_wave(channel, wave_index);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
        wave_index += 1;
    }
    // Channel-wide default effects.
    app.{
        1 |> text_size(),
        44 |> text(181, "FX", 205 |> rgb(140, 168)),
    }
    var effect_index: i64 = 0;
    while effect_index < EDITOR_EFFECTS {
        let {
            bit: i64 = effect_index |> effect_bit(),
            active: bool = (score |> channel_fx(channel)) & bit != 0
        };
        if app |> draw_chip(90 + effect_index * 86 |> make_box(174, 80, 22),
            effect_index |> effect_name(),
            active,
            channel_color_now) {
            score |> toggle_channel_fx(channel, bit);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_CLICK);
        }
        effect_index += 1;
    }

    if channel == CH_DRUMS {
        app |> draw_drum_grid(w, score, channel, channel_color_now);
    } else {
        app |> draw_pitch_grid(w, score, channel, channel_color_now);
    }
    if w.editor_playing && play_step >= section_first && play_step < section_first + 16 {
        let {
            play_col: i64 = play_step - section_first,
            play_x: i64 = EDITOR_GRID_X + play_col * EDITOR_CELL_W + 19,
            play_color: u32 = mix(rgb(10, 24) <| 8, 0.35) <| track_color_now
        };
        app.fill_rect(play_x, EDITOR_GRID_Y - 6, 2, grid_height + 12, play_color);
    }
    app.rect(EDITOR_GRID_X - 1,
        EDITOR_GRID_Y - 1,
        EDITOR_CELL_W * 16 + 2,
        grid_height + 1,
        120 |> rgb(82, 110));

    // Track chips (MENU / COMBAT / BOSS) below the piano roll.
    var track_index: i64 = 0;
    while track_index < 3 {
        let track_y: i64 = EDITOR_GRID_Y + grid_height + 12;
        if app |> draw_chip(44 + track_index * 148 |> make_box(track_y, 140, 26),
            track_index |> track_name(),
            w.editor_track == track_index,
            track_index |> track_color()) {
            w.editor_track = track_index;
            w.editor_playing = false;
            w.editor_play_start = 0.0;
            w.editor_sel_on = false;
            w.editor_sel_dragging = false;
            w.editor_hist_count = 0;
            w.editor_hist_pos = 0;
            w.editor_solo_active = false;
            w.editor_solo_channel = -1;
            audio::sfx(app, audio::UI_MOVE);
        }
        track_index += 1;
    }

    let {
        readout_cursor_step: i64 = section_first + w.editor_col,
        cursor_pitch: i64 = EDITOR_HIGH_PITCH - w.editor_row
    };
    var cursor_has_note: bool = false;
    if readout_cursor_step < steps {
        if channel == CH_DRUMS {
            let code: i64 = score |> note_at(CH_DRUMS, readout_cursor_step);
            cursor_has_note = code & (w.editor_row |> drum_bit()) != 0;
        } else {
            cursor_has_note = score |> note_at(channel, readout_cursor_step) == cursor_pitch;
        }
    }

    // Right readout: cursor pitch or drum row.
    app.{
        1 |> text_size(),
        846 |> text(210, "CURSOR", 205 |> rgb(140, 168)),
    }
    if channel == CH_DRUMS {
        app.{
            2 |> text_size(),
            846 |> text(228, w.editor_row |> drum_name(), channel_color_now),
        }
    } else {
        app.{
            2 |> text_size(),
            846 |> text(228, cursor_pitch |> pitch_semitone() |> pitch_letter(), channel_color_now),
        }
        app.number(874, 224, cursor_pitch |> pitch_octave(), channel_color_now, 2);
    }

    // Actual note stored at the cursor step, so a click on a note shows it.
    app.{
        1 |> text_size(),
        846 |> text(242, "NOTE", 205 |> rgb(140, 168)),
    }
    let note_step: i64 = section_first + w.editor_col;
    if channel == CH_DRUMS {
        let note_code: i64 = if note_step < steps { score |> note_at(channel, note_step) } else { 0 };
        app.{
            1 |> text_size(),
            846 |> text(254, note_code |> drum_hits_label(), channel_color_now),
        }
    } else {
        let note_value: i64 = if note_step < steps { score |> note_at(channel, note_step) } else { NOTE_REST };
        if note_value == NOTE_REST {
            app.{
                2 |> text_size(),
                846 |> text(254, "-", 170 |> rgb(120, 140)),
            }
        } else {
            app.{
                2 |> text_size(),
                846 |> text(254, note_value |> pitch_semitone() |> pitch_letter(), channel_color_now),
            }
            app.number(874, 250, note_value |> pitch_octave(), channel_color_now, 2);
        }
    }

    // Selected note length.
    app.{
        1 |> text_size(),
        846 |> text(272, "LEN", 205 |> rgb(140, 168)),
    }
    if cursor_has_note && channel |> is_pitched() {
        app.number(846,
            288,
            note_length(score, channel, readout_cursor_step),
            channel_color_now,
            2);
    } else {
        app.{
            2 |> text_size(),
            846 |> text(288, "-", 170 |> rgb(120, 140)),
        }
    }
    let minus_hit: bool = app |> draw_chip(846 |> make_box(310, 36, 24),
        "-",
        false,
        channel_color_now);
    let plus_hit: bool = app |> draw_chip(888 |> make_box(310, 36, 24),
        "+",
        false,
        channel_color_now);
    let {
        key_shorter: bool = app.just_pressed(ACTION_PAUSE),
        key_longer: bool = app.just_pressed(ACTION_USE),
        want_shorter: bool = minus_hit || key_shorter,
        want_longer: bool = plus_hit || key_longer
    };
    if want_shorter {
        if score |> adjust_note_length(channel, readout_cursor_step, -1) {
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if want_longer {
        if score |> adjust_note_length(channel, readout_cursor_step, 1) {
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }

    // Per-note effect override for the step under the cursor.
    app.{
        1 |> text_size(),
        846 |> text(352, "NOTE FX", 205 |> rgb(140, 168)),
    }
    var note_effect_index: i64 = 0;
    while note_effect_index < EDITOR_EFFECTS {
        let {
            note_bit: i64 = note_effect_index |> effect_bit(),
            chip_x: i64 = 846 + note_effect_index % 2 * 42,
            chip_y: i64 = 368 + note_effect_index / 2 * 24,
            chip_state: i64 = target_fx_state(score, w, channel, note_bit)
        };
        if app |> draw_chip_state(chip_x |> make_box(chip_y, 36, 20),
            note_effect_index |> effect_name(),
            chip_state,
            channel_color_now) {
            if w |> target_has_notes(score, channel) {
                score |> apply_target_fx(w, channel, note_bit);
                w |> commit_edit(score);
                audio::sfx(app, audio::UI_CLICK);
            }
        }
        note_effect_index += 1;
    }
    let fx_default_active: bool = score |> target_fx_default_all(w, channel);
    if app |> draw_chip(888 |> make_box(416, 36, 20), "DEF", fx_default_active, channel_color_now) {
        if w |> target_has_notes(score, channel) {
            score |> reset_target_fx(w, channel);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if w |> target_has_notes(score, channel) {
        app.{
            1 |> text_size(),
            846 |> text(446, if w.editor_sel_on { "SEL FX" } else if score |> note_fx_custom(channel, readout_cursor_step) { "CUSTOM" } else { "DEFAULT" }, 200 |> rgb(160, 190)),
        }
    }

    // Selection readout and batch operations for the dragged notes.
    app.{
        1 |> text_size(),
        846 |> text(464, "SEL", 205 |> rgb(140, 168)),
    }
    app.number(882, 464, selection_note_count(w, score, channel), channel_color_now, 1);
    if app |> draw_chip_icon(846 |> make_box(482, 30, 20), ICON_UP, "UP", channel_color_now) {
        if w.editor_sel_on && score |> move_selection(w, channel, -1) {
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if app |> draw_chip_icon(879 |> make_box(482, 40, 20), ICON_DOWN, "DOWN", channel_color_now) {
        if w.editor_sel_on && score |> move_selection(w, channel, 1) {
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }
    if app |> draw_chip_icon(922 |> make_box(482, 34, 20), ICON_DEL, "DEL", channel_color_now) {
        if w.editor_sel_on {
            score |> delete_selection(w, channel);
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_BACK);
        }
    }
    if app |> draw_chip_icon(846 |> make_box(506, 36, 20), ICON_COPY, "COPY", channel_color_now) {
        if w.editor_sel_on {
            if score |> copy_selection(w, channel) {
                audio::sfx(app, audio::UI_CLICK);
            }
        }
    }
    if app |> draw_chip_icon(885 |> make_box(506, 30, 20), ICON_CUT, "CUT", channel_color_now) {
        if w.editor_sel_on {
            if score |> copy_selection(w, channel) {
                score |> delete_selection(w, channel);
                w |> commit_edit(score);
                audio::sfx(app, audio::UI_BACK);
            }
        }
    }
    if app |> draw_chip_icon(918 |> make_box(506, 40, 20), ICON_PASTE, "PASTE", channel_color_now) {
        if score |> paste_clipboard(w, channel) {
            w |> commit_edit(score);
            audio::sfx(app, audio::UI_MOVE);
        }
    }

    // Enter toggles the cell under the cursor; Space plays from the cursor.
    if app.just_pressed(ACTION_ACCEPT) && !app.just_pressed(ACTION_SPACE) {
        if channel == CH_DRUMS {
            if score |> toggle_drum_bit(channel, readout_cursor_step, w.editor_row) {
                w |> commit_edit(score);
                audio::sfx(app, audio::SHOT_LIGHT);
            }
        } else if score |> toggle_cell(channel, readout_cursor_step, cursor_pitch) {
            w |> commit_edit(score);
            audio::sfx(app, audio::SHOT_LIGHT);
        }
    }
    // Click and drag selects a region of the grid. A simple click just moves
    // the cursor and shows the note under it; toggling happens with Enter.
    let {mx: i64 = app.input.mouse_x, my: i64 = app.input.mouse_y};
    let {
        in_x: bool = mx >= EDITOR_GRID_X && mx < EDITOR_GRID_X + 16 * EDITOR_CELL_W,
        grid_bottom: i64 = if channel == CH_DRUMS { EDITOR_GRID_Y + EDITOR_DRUM_ROWS * EDITOR_DRUM_H } else { EDITOR_GRID_Y + EDITOR_ROWS * EDITOR_CELL_H },
        in_grid: bool = in_x && my >= EDITOR_GRID_Y && my < grid_bottom
    };
    if app.input.clicked && in_grid {
        let {
            click_col: i64 = (mx - EDITOR_GRID_X) / EDITOR_CELL_W,
            click_row: i64 = if channel == CH_DRUMS { (my - EDITOR_GRID_Y) / EDITOR_DRUM_H } else { (my - EDITOR_GRID_Y) / EDITOR_CELL_H }
        };
        w.editor_col = click_col;
        w.editor_row = click_row;
        w.editor_grid_focus = true;
        w.editor_sel_on = true;
        w.editor_sel_dragging = true;
        w.editor_sel_col0 = click_col;
        w.editor_sel_row0 = click_row;
        w.editor_sel_col1 = click_col;
        w.editor_sel_row1 = click_row;
        audio::sfx(app, audio::UI_MOVE);
    } else if w.editor_sel_dragging && app.input.mouse_down {
        if in_grid {
            let {
                drag_col: i64 = (mx - EDITOR_GRID_X) / EDITOR_CELL_W,
                drag_row: i64 = if channel == CH_DRUMS { (my - EDITOR_GRID_Y) / EDITOR_DRUM_H } else { (my - EDITOR_GRID_Y) / EDITOR_CELL_H }
            };
            w.editor_sel_col1 = drag_col;
            w.editor_sel_row1 = drag_row;
        }
    } else if w.editor_sel_dragging && !app.input.mouse_down {
        w.editor_sel_dragging = false
    }
    // A soft pulse marker in the corner while preview is playing.
    if w.editor_playing {
        let pulse: i64 = (sin(app.time * 5.0) * 4.0) as i64;
        app.{
            fill_circle(WIDTH - 44, 34, 9 + pulse, track_color_now |> mix(20 |> rgb(20, 40), 0.3)),
            fill_circle(WIDTH - 44, 34, 6, track_color_now),
        }
    }
    app.{
        1 |> text_size(),
        WIDTH / 2 |> text_centered(HEIGHT - 20, "ARROWS MOVE - SHIFT/CTRL+UP/DOWN MOVE SEL - CTRL+C/X/V - ENTER NOTE - SPACE PLAY - E/P LENGTH - V CHANNEL - 1-3 TRACK - ESC BACK", 200 |> rgb(150, 178)),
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
    if w.editor_section < 0 || w.editor_section >= EDITOR_SECTIONS {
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
    }
    if app.just_pressed(ACTION_CANCEL) || app.just_pressed(ACTION_MENU) {
        w.editor_playing = false;
        audio::editor_music(app, w.editor_track, false);
        app.go_to(SCENE_MENU);
        ret;
    }
    if app.just_pressed(ACTION_WEAPON_1) {
        w.editor_track = 0;
        w.editor_playing = false;
        w.editor_hist_count = 0;
        w.editor_hist_pos = 0;
        w.editor_solo_active = false;
        w.editor_solo_channel = -1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_WEAPON_2) {
        w.editor_track = 1;
        w.editor_playing = false;
        w.editor_hist_count = 0;
        w.editor_hist_pos = 0;
        w.editor_solo_active = false;
        w.editor_solo_channel = -1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_WEAPON_3) {
        w.editor_track = 2;
        w.editor_playing = false;
        w.editor_hist_count = 0;
        w.editor_hist_pos = 0;
        w.editor_solo_active = false;
        w.editor_solo_channel = -1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_AKIMBO) && !app.input.ctrl_down {
        w.editor_layer = (w.editor_layer + 1) % EDITOR_CHANNELS;
        if w.editor_layer == CH_DRUMS && w.editor_row >= EDITOR_DRUM_ROWS {
            w.editor_row = 0
        }
        w.editor_sel_on = false;
        w.editor_sel_dragging = false;
        audio::sfx(app, audio::UI_MOVE);
    }
    let {
        go_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        go_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT),
        go_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
        go_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN)
    };
    if go_left || go_right {
        if app.input.ctrl_down {
            if go_left {
                w.editor_section = (w.editor_section + EDITOR_SECTIONS - 1) % EDITOR_SECTIONS;
            } else {
                w.editor_section = (w.editor_section + 1) % EDITOR_SECTIONS;
            }
        } else {
            let step_cols: i64 = if app.input.shift_down { 4 } else { 1 };
            var cursor_pos: i64 = w.editor_section * STEPS_PER_SECTION + w.editor_col;
            if go_left {
                cursor_pos -= step_cols
            } else {
                cursor_pos += step_cols
            }
            let max_pos: i64 = EDITOR_SECTIONS * STEPS_PER_SECTION - 1;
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
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_down && !sel_down && w.editor_row < max_row {
        w.editor_row += 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_left || go_right || go_up || go_down {
        w.editor_grid_focus = true;
    }
    if go_left || go_right || (go_up && !sel_up) || (go_down && !sel_down) {
        w.editor_sel_on = false;
        w.editor_sel_dragging = false;
    }
    if w.editor_playing {
        audio::editor_music(app, w.editor_track, true);
    } else {
        audio::editor_music(app, w.editor_track, false);
    }
    if w.editor_track == 0 {
        app |> draw_music_editor_body(w, menu);
    } else if w.editor_track == 1 {
        app |> draw_music_editor_body(w, combat);
    } else {
        app |> draw_music_editor_body(w, boss);
    }
}
