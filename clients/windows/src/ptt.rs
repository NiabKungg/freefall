//! Push-to-talk hotkey parser (OS-neutral, unit-tested on any OS).
//!
//! Default: `ctrl+shift+space` (same as macOS with multiple keyboard layouts).
//! Supports combinations like `ctrl+shift+space`, `alt+space`, `right-alt`, `f9`, `capslock`.

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PttHotkey {
    /// Each inner Vec is an OR-group of Windows virtual-key codes (e.g. Left or Right Ctrl).
    /// All outer groups must be pressed simultaneously to trigger recording.
    pub groups: Vec<Vec<i32>>,
    pub label: String,
}

impl PttHotkey {
    pub fn parse(spec: &str) -> Result<Self, String> {
        let mut groups = Vec::new();
        for raw in spec.split('+') {
            let token = raw.trim().to_ascii_lowercase();
            if token.is_empty() {
                continue;
            }
            let vks = match token.as_str() {
                "ctrl" | "control" => vec![0xA2, 0xA3], // VK_LCONTROL, VK_RCONTROL
                "lctrl" | "left-ctrl" => vec![0xA2],
                "rctrl" | "right-ctrl" => vec![0xA3],
                "shift" => vec![0xA0, 0xA1], // VK_LSHIFT, VK_RSHIFT
                "lshift" | "left-shift" => vec![0xA0],
                "rshift" | "right-shift" => vec![0xA1],
                "alt" | "option" => vec![0xA4, 0xA5], // VK_LMENU, VK_RMENU
                "lalt" | "left-alt" => vec![0xA4],
                "ralt" | "right-alt" => vec![0xA5],
                "space" | "spacebar" => vec![0x20],
                "capslock" | "caps" => vec![0x14],
                "scrolllock" => vec![0x91],
                "pause" => vec![0x13],
                "f1" => vec![0x70],
                "f2" => vec![0x71],
                "f3" => vec![0x72],
                "f4" => vec![0x73],
                "f5" => vec![0x74],
                "f6" => vec![0x75],
                "f7" => vec![0x76],
                "f8" => vec![0x77],
                "f9" => vec![0x78],
                "f10" => vec![0x79],
                "f11" => vec![0x7A],
                "f12" => vec![0x7B],
                other => return Err(format!("unknown PTT hotkey token: {other:?}")),
            };
            groups.push(vks);
        }
        if groups.is_empty() {
            return Err("PTT hotkey cannot be empty".into());
        }
        Ok(PttHotkey {
            groups,
            label: spec.trim().to_string(),
        })
    }

    pub fn is_held(&self, is_down: impl Fn(i32) -> bool) -> bool {
        self.groups.iter().all(|alts| alts.iter().any(|&vk| is_down(vk)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_default_ctrl_shift_space() {
        let hk = PttHotkey::parse("ctrl+shift+space").unwrap();
        assert_eq!(hk.groups.len(), 3);
        assert!(hk.is_held(|vk| matches!(vk, 0xA2 | 0xA0 | 0x20)));
        assert!(hk.is_held(|vk| matches!(vk, 0xA3 | 0xA1 | 0x20)));
        assert!(!hk.is_held(|vk| matches!(vk, 0xA2 | 0x20)));
    }

    #[test]
    fn parses_single_key_and_rejects_bad_tokens() {
        let hk = PttHotkey::parse("right-alt").unwrap();
        assert!(hk.is_held(|vk| vk == 0xA5));
        assert!(!hk.is_held(|vk| vk == 0xA4));
        assert!(PttHotkey::parse("ctrl+bogus").is_err());
        assert!(PttHotkey::parse("   ").is_err());
    }
}
