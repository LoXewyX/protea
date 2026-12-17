// The shop room's stock, trading and shopkeeper dialogue. The room itself has
// no enemies; the counter sells gear and three cards, and buys cards back for
// less than their purchase price.

use std::random;

use orb_drift::{
    core::{
        AMMO_RESERVE_MAX,
        apply_card,
        card_sell_price,
        remove_card,
        SHOP_WARES,
        ware_price,
        World,
    },
    sim::cards::record_owned_card,
};

pub const SHOP_LINES: i64 = 4;

pub fn shop_line(index: i64) -> &str {
    var line: i64 = index % SHOP_LINES;
    if line < 0 {
        line += SHOP_LINES
    }
    ret match line {
        0 => "Fresh stock. Coins first.",
        1 => "Bring me cards, I pay in coins.",
        2 => "The heavy crate is worth it.",
        _ => "No refunds. Plenty of ammo, though.",
    };
}

// The high-tier pool behind a chest and the shop's third card: epic,
// legendary or mythic, never anything cheaper.
fn roll_epic_card(w: &mut World) -> i64 {
    let roll: i64 = &mut w.rng |> random::next_range(3);
    match roll {
        0 => 9,
        1 => 10,
        _ => 15,
    }
}

fn roll_legendary_card(w: &mut World) -> i64 {
    let roll: i64 = &mut w.rng |> random::next_range(4);
    match roll {
        0 => 8,
        1 => 11,
        2 => 12,
        _ => 13,
    }
}

pub fn roll_high_card(w: &mut World) -> i64 {
    let roll: i64 = &mut w.rng |> random::next_range(100);
    match roll {
        0..=44 => w |> roll_epic_card(),
        45..=84 => w |> roll_legendary_card(),
        _ => 14,
    }
}

// Pick a card from [low, high] that differs from the earlier counter slots.
fn roll_shop_card_in(w: &mut World, slot: i64, low: i64, high: i64) -> i64 {
    var {value: i64 = 0, tries: i64 = 0};
    while tries < 64 {
        value = low + (&mut w.rng |> random::next_range(high - low + 1));
        var {clash: bool = false, check: i64 = 0};
        while check < slot {
            if w.shop_card[check] == value {
                clash = true
            }
            check += 1;
        }
        if !clash {
            ret value
        }
        tries += 1;
    }
    low
}

// Two lower-tier cards and one from the high pool, rolled once per run.
pub fn roll_shop_stock(w: &mut World) {
    w.shop_card[0] = w |> roll_shop_card_in(0, 0, 7);
    w.shop_card[1] = w |> roll_shop_card_in(1, 0, 7);
    w.shop_card[2] = w |> roll_high_card();
}

fn add_ammo(w: &mut World, slot: i64, amount: i64) {
    if slot <= 0 || slot >= 3 || amount <= 0 {
        ret
    }
    let space: i64 = w.mag_size[slot] - w.mag[slot];
    if space >= amount {
        w.mag[slot] += amount;
        ret;
    }
    w.mag[slot] = w.mag_size[slot];
    w.reserve[slot] += amount - space;
    if w.reserve[slot] > AMMO_RESERVE_MAX {
        w.reserve[slot] = AMMO_RESERVE_MAX
    }
}

// 0 bought, 1 gone, 2 too poor, 3 hearts already full.
pub fn buy_ware(w: &mut World, ware: i64) -> i64 {
    if ware < 0 || ware >= SHOP_WARES || w.shop_sold[ware] {
        ret 1
    }
    let price: i64 = w |> ware_price(ware);
    if w.coins < price {
        ret 2
    }
    if ware == 0 && w.lives >= w.max_lives {
        ret 3
    }
    w.coins -= price;
    match ware {
        0 => {
            w.lives += 1;
        },
        1 => {
            // The light gun reloads for free, so the pack just tops it up now.
            w.mag[0] = w.mag_size[0];
        },
        2 => w |> add_ammo(2, 4),
        _ => {
            let card: i64 = w.shop_card[ware - 3];
            w |> apply_card(card);
            w |> record_owned_card(card);
        },
    }
    w.shop_sold[ware] = true;
    0
}

// 0 sold, 1 nothing in that album slot. Selling a card also reverses its
// effect, so a sold Magnet Coil stops pulling drops.
pub fn sell_card(w: &mut World, slot: i64) -> i64 {
    if slot < 0 || slot >= w.owned_count {
        ret 1
    }
    let card: i64 = w.owned_cards[slot];
    w.coins += card |> card_sell_price();
    var shift: i64 = slot;
    while shift + 1 < w.owned_count {
        w.owned_cards[shift] = w.owned_cards[shift + 1];
        shift += 1;
    }
    w.owned_count -= 1;
    w |> remove_card(card);
    0
}
