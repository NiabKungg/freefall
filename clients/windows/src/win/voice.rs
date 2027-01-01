//! Windows microphone capture using Win32 `waveIn` API.
//!
//! Supports three modes over 24 kHz 16-bit mono PCM (`MediaKind::AudioIn`):
//! - `Ptt`: captures only while the PTT hotkey is held (strict FIFO ring, chord & tap guard).
//! - `HandsFree`: continuous adaptive-RMS VAD with 320 ms pre-roll buffer and 720 ms silence
//!   hangover so the user can speak or barge in without holding any key.
//! - `LiveStream`: continuous 80 ms PCM streaming directly to Brain's full-duplex Live Mode.

use std::collections::VecDeque;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use freefall_client_core::runner::VoiceEvent;
use windows::Win32::Media::Audio::{
    CALLBACK_NULL, HWAVEIN, WAVE_FORMAT_PCM, WAVE_MAPPER, WAVEFORMATEX, WAVEHDR, WAVEINCAPSW, WHDR_DONE,
    waveInAddBuffer, waveInClose, waveInGetDevCapsW, waveInGetNumDevs, waveInOpen, waveInPrepareHeader, waveInReset,
    waveInStart, waveInStop, waveInUnprepareHeader,
};
use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;

use crate::ptt::PttHotkey;

const SAMPLE_RATE: u32 = 24_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const CHUNK_MS: u32 = 80;
const CHUNK_BYTES: usize = (SAMPLE_RATE * CHUNK_MS / 1000) as usize * 2;
const NUM_BUFFERS: usize = 6;
/// Keep recording briefly after releasing the PTT hotkey so the final syllable
/// (e.g. "Chrome", "Line", "Notepad") is never cut off.
const TAIL_HOLD: Duration = Duration::from_millis(160);
/// Minimum hold duration before sending audio, filtering out accidental taps.
const MIN_HOLD: Duration = Duration::from_millis(250);
const VK_TAB: i32 = 0x09;
const VK_ESCAPE: i32 = 0x1B;
const VK_F4: i32 = 0x73;

/// Number of 80 ms pre-roll chunks kept in Hands-Free mode (~320 ms).
const VAD_PREROLL_CHUNKS: usize = 4;
/// Consecutive loud 80 ms chunks required to trigger speech start (~160 ms).
const VAD_START_CHUNKS: usize = 2;
/// Consecutive quiet 80 ms chunks required to end an utterance (~1,200 ms) so
/// natural Thai mid-sentence pauses do not split a single command in half.
const VAD_END_SILENCE_CHUNKS: usize = 15;
/// Safety cap for one hands-free utterance (~24 seconds).
const VAD_MAX_UTTERANCE_CHUNKS: usize = 300;
/// Minimum RMS floor (in 16-bit PCM units, 0..32768) for speech detection.
const VAD_MIN_SPEECH_RMS: f32 = 420.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaptureMode {
    Ptt,
    HandsFree,
    LiveStream,
}

pub type MicLevelCallback = Arc<dyn Fn(f32) + Send + Sync>;

pub struct PttCapture {
    rx: Receiver<VoiceEvent>,
    stopping: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

impl PttCapture {
    pub fn start(hotkey_spec: &str) -> Result<Self, String> {
        Self::start_mode(hotkey_spec, CaptureMode::Ptt)
    }

    pub fn start_mode(hotkey_spec: &str, mode: CaptureMode) -> Result<Self, String> {
        Self::start_with_level(hotkey_spec, mode, None)
    }

    pub fn start_with_level(
        hotkey_spec: &str,
        mode: CaptureMode,
        level_cb: Option<MicLevelCallback>,
    ) -> Result<Self, String> {
        let hotkey = PttHotkey::parse(hotkey_spec)?;
        let (device_id, device_name) = pick_microphone();
        eprintln!("voice: microphone = {device_name} (device_id={device_id}, mode={mode:?})");
        let (tx, rx) = channel::<VoiceEvent>();
        let stopping = Arc::new(AtomicBool::new(false));
        let stop_flag = stopping.clone();

        let handle = std::thread::Builder::new()
            .name("freefall-ptt-audio".into())
            .spawn(move || match mode {
                CaptureMode::Ptt => ptt_loop(hotkey, device_id, tx, stop_flag, level_cb),
                CaptureMode::HandsFree => continuous_loop(Some(hotkey), device_id, false, tx, stop_flag, level_cb),
                CaptureMode::LiveStream => continuous_loop(None, device_id, true, tx, stop_flag, level_cb),
            })
            .map_err(|e| format!("voice: cannot spawn audio thread: {e}"))?;

        Ok(PttCapture {
            rx,
            stopping,
            handle: Some(handle),
        })
    }

    pub fn drain(&self) -> Vec<VoiceEvent> {
        self.rx.try_iter().collect()
    }
}

impl Drop for PttCapture {
    fn drop(&mut self) {
        self.stopping.store(true, Ordering::SeqCst);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

/// Enumerate Windows waveIn capture devices and pick the best microphone.
///
/// If `FREEFALL_MIC` is set, picks the first device whose name contains it
/// (case-insensitive). Otherwise avoids Bluetooth "Hands-Free" devices (which
/// drop quality to 8 kHz HFP and add ~500 ms switchover delay on every open)
/// when a clean built-in/USB microphone is available.
fn pick_microphone() -> (u32, String) {
    let count = unsafe { waveInGetNumDevs() };
    let mut devices: Vec<(u32, String)> = Vec::new();
    for id in 0..count {
        let mut caps = WAVEINCAPSW::default();
        let rc = unsafe { waveInGetDevCapsW(id as usize, &mut caps, std::mem::size_of::<WAVEINCAPSW>() as u32) };
        if rc == 0 {
            let pname = caps.szPname;
            let end = pname.iter().position(|&c| c == 0).unwrap_or(pname.len());
            let name = String::from_utf16_lossy(&pname[..end]).trim().to_string();
            devices.push((id, name));
        }
    }
    if let Ok(pref) = std::env::var("FREEFALL_MIC") {
        let needle = pref.trim().to_ascii_lowercase();
        if !needle.is_empty()
            && let Some((id, name)) = devices.iter().find(|(_, n)| n.to_ascii_lowercase().contains(&needle))
        {
            return (*id, name.clone());
        }
    }
    // Prefer a non-Bluetooth Hands-Free microphone (e.g. Realtek Microphone Array / USB mic).
    if let Some((id, name)) = devices.iter().find(|(_, n)| {
        let l = n.to_ascii_lowercase();
        !l.contains("hands-free") && !l.contains("stereo mix") && !l.contains("loopback")
    }) {
        return (*id, name.clone());
    }
    if let Some((id, name)) = devices.first() {
        return (*id, name.clone());
    }
    (WAVE_MAPPER, "Windows default".into())
}

fn key_down(vk: i32) -> bool {
    // SAFETY: GetAsyncKeyState is a plain OS state read.
    unsafe { GetAsyncKeyState(vk) < 0 }
}

fn peak_percent(pcm16: &[u8]) -> u8 {
    let mut peak: i32 = 0;
    for pair in pcm16.chunks_exact(2) {
        let s = i16::from_le_bytes([pair[0], pair[1]]) as i32;
        peak = peak.max(s.abs());
    }
    ((peak * 100) / 32768).min(100) as u8
}

pub(crate) fn rms_level(pcm16: &[u8]) -> f32 {
    let mut sum_sq: f64 = 0.0;
    let mut count: usize = 0;
    for pair in pcm16.chunks_exact(2) {
        let s = i16::from_le_bytes([pair[0], pair[1]]) as f64;
        sum_sq += s * s;
        count += 1;
    }
    if count == 0 {
        0.0
    } else {
        (sum_sq / count as f64).sqrt() as f32
    }
}

pub(crate) fn normalized_mic_level(pcm16: &[u8]) -> f32 {
    let rms = rms_level(pcm16);
    ((rms - 85.0).max(0.0) / 2400.0).sqrt().clamp(0.0, 1.0)
}

fn open_wave_in(device_id: u32) -> Option<HWAVEIN> {
    let format = WAVEFORMATEX {
        wFormatTag: WAVE_FORMAT_PCM as u16,
        nChannels: CHANNELS,
        nSamplesPerSec: SAMPLE_RATE,
        nAvgBytesPerSec: SAMPLE_RATE * (CHANNELS as u32) * (BITS_PER_SAMPLE as u32 / 8),
        nBlockAlign: CHANNELS * (BITS_PER_SAMPLE / 8),
        wBitsPerSample: BITS_PER_SAMPLE,
        cbSize: 0,
    };
    let mut hwi = HWAVEIN::default();
    let mut rc = unsafe { waveInOpen(Some(&mut hwi), device_id, &format, None, None, CALLBACK_NULL) };
    if rc != 0 && device_id != WAVE_MAPPER {
        rc = unsafe { waveInOpen(Some(&mut hwi), WAVE_MAPPER, &format, None, None, CALLBACK_NULL) };
    }
    if rc != 0 {
        eprintln!("voice: waveInOpen failed (code {rc}); check Windows microphone permission/device");
        return None;
    }
    Some(hwi)
}

fn ptt_loop(
    hotkey: PttHotkey,
    device_id: u32,
    tx: Sender<VoiceEvent>,
    stopping: Arc<AtomicBool>,
    level_cb: Option<MicLevelCallback>,
) {
    while !stopping.load(Ordering::SeqCst) {
        if !hotkey.is_held(key_down) {
            std::thread::sleep(Duration::from_millis(12));
            continue;
        }
        record_while_held(&hotkey, device_id, &tx, &stopping, level_cb.as_ref());
        if let Some(cb) = level_cb.as_ref() {
            cb(0.0);
        }
        while !stopping.load(Ordering::SeqCst) && hotkey.is_held(key_down) {
            std::thread::sleep(Duration::from_millis(12));
        }
    }
}

fn record_while_held(
    hotkey: &PttHotkey,
    device_id: u32,
    tx: &Sender<VoiceEvent>,
    stopping: &AtomicBool,
    level_cb: Option<&MicLevelCallback>,
) {
    let Some(hwi) = open_wave_in(device_id) else {
        std::thread::sleep(Duration::from_millis(500));
        return;
    };

    let mut bufs: Vec<Box<[u8]>> = (0..NUM_BUFFERS)
        .map(|_| vec![0u8; CHUNK_BYTES].into_boxed_slice())
        .collect();
    let mut headers: Vec<Box<WAVEHDR>> = bufs
        .iter_mut()
        .map(|b| {
            Box::new(WAVEHDR {
                lpData: windows::core::PSTR(b.as_mut_ptr()),
                dwBufferLength: CHUNK_BYTES as u32,
                ..Default::default()
            })
        })
        .collect();

    let hdr_size = std::mem::size_of::<WAVEHDR>() as u32;
    for h in &mut headers {
        unsafe {
            let _ = waveInPrepareHeader(hwi, h.as_mut(), hdr_size);
            let _ = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
        }
    }
    unsafe {
        let _ = waveInStart(hwi);
    }

    // Strict FIFO ring index so audio chunks are NEVER reordered across wraps.
    let mut next_idx: usize = 0;
    let mut total_bytes: usize = 0;
    let mut max_peak: u8 = 0;
    let started_at = Instant::now();
    let mut released_at: Option<Instant> = None;
    let mut aborted_chord = false;

    while !stopping.load(Ordering::SeqCst) {
        if key_down(VK_TAB) || key_down(VK_F4) || key_down(VK_ESCAPE) {
            aborted_chord = true;
            break;
        }
        if hotkey.is_held(key_down) {
            released_at = None;
        } else {
            let since = *released_at.get_or_insert_with(Instant::now);
            if since.elapsed() >= TAIL_HOLD {
                break;
            }
        }

        let mut progressed = false;
        while (headers[next_idx].dwFlags & WHDR_DONE) != 0 {
            let h = &mut headers[next_idx];
            let recorded = (h.dwBytesRecorded as usize).min(CHUNK_BYTES);
            if recorded >= 2 {
                let even = recorded & !1;
                // SAFETY: lpData points to our boxed buffer of length CHUNK_BYTES.
                let slice = unsafe { std::slice::from_raw_parts(h.lpData.0, even) };
                if let Some(cb) = level_cb {
                    cb(normalized_mic_level(slice));
                }
                max_peak = max_peak.max(peak_percent(slice));
                total_bytes += even;
                let _ = tx.send(VoiceEvent::AudioChunk(slice.to_vec()));
            }
            h.dwFlags &= !WHDR_DONE;
            h.dwBytesRecorded = 0;
            unsafe {
                let _ = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
            }
            next_idx = (next_idx + 1) % NUM_BUFFERS;
            progressed = true;
        }
        if !progressed {
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    unsafe {
        let _ = waveInStop(hwi);
        let _ = waveInReset(hwi);
    }
    // Drain remaining buffers strictly in FIFO order starting from `next_idx`.
    for offset in 0..NUM_BUFFERS {
        let idx = (next_idx + offset) % NUM_BUFFERS;
        let h = &mut headers[idx];
        let recorded = (h.dwBytesRecorded as usize).min(CHUNK_BYTES);
        if recorded >= 2 {
            let even = recorded & !1;
            let slice = unsafe { std::slice::from_raw_parts(h.lpData.0, even) };
            max_peak = max_peak.max(peak_percent(slice));
            total_bytes += even;
            let _ = tx.send(VoiceEvent::AudioChunk(slice.to_vec()));
        }
        unsafe {
            let _ = waveInUnprepareHeader(hwi, h.as_mut(), hdr_size);
        }
    }
    unsafe {
        let _ = waveInClose(hwi);
    }

    let held_dur = released_at
        .map(|r| r.saturating_duration_since(started_at))
        .unwrap_or_else(|| started_at.elapsed());
    if aborted_chord || held_dur < MIN_HOLD {
        if aborted_chord {
            eprintln!("voice: ignored shortcut chord (Alt+Tab/F4/Esc)");
        }
        return;
    }

    if total_bytes > 0 && !stopping.load(Ordering::SeqCst) {
        let secs = total_bytes as f64 / (SAMPLE_RATE as f64 * 2.0);
        eprintln!("voice: captured {secs:.2}s (peak={max_peak}%)");
        let _ = tx.send(VoiceEvent::AudioEnd);
    }
}

/// Keeps `waveIn` open continuously for either:
/// - `live_stream = true`: forwards every 80 ms chunk directly to Brain's Live Mode.
/// - `live_stream = false`: Hands-Free adaptive-RMS VAD with pre-roll & silence hangover.
fn continuous_loop(
    hotkey: Option<PttHotkey>,
    device_id: u32,
    live_stream: bool,
    tx: Sender<VoiceEvent>,
    stopping: Arc<AtomicBool>,
    level_cb: Option<MicLevelCallback>,
) {
    let Some(hwi) = open_wave_in(device_id) else {
        return;
    };

    let mut bufs: Vec<Box<[u8]>> = (0..NUM_BUFFERS)
        .map(|_| vec![0u8; CHUNK_BYTES].into_boxed_slice())
        .collect();
    let mut headers: Vec<Box<WAVEHDR>> = bufs
        .iter_mut()
        .map(|b| {
            Box::new(WAVEHDR {
                lpData: windows::core::PSTR(b.as_mut_ptr()),
                dwBufferLength: CHUNK_BYTES as u32,
                ..Default::default()
            })
        })
        .collect();

    let hdr_size = std::mem::size_of::<WAVEHDR>() as u32;
    for h in &mut headers {
        unsafe {
            let _ = waveInPrepareHeader(hwi, h.as_mut(), hdr_size);
            let _ = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
        }
    }
    unsafe {
        let _ = waveInStart(hwi);
    }

    let mut next_idx: usize = 0;
    let mut noise_floor: f32 = 180.0;
    let mut preroll: VecDeque<Vec<u8>> = VecDeque::with_capacity(VAD_PREROLL_CHUNKS + 1);
    let mut speaking = false;
    let mut loud_streak: usize = 0;
    let mut silence_streak: usize = 0;
    let mut utt_chunks: usize = 0;
    let mut utt_bytes: usize = 0;
    let mut utt_peak: u8 = 0;

    while !stopping.load(Ordering::SeqCst) {
        let mut progressed = false;
        while (headers[next_idx].dwFlags & WHDR_DONE) != 0 {
            let h = &mut headers[next_idx];
            let recorded = (h.dwBytesRecorded as usize).min(CHUNK_BYTES);
            if recorded >= 2 {
                let even = recorded & !1;
                // SAFETY: lpData points to our boxed buffer of length CHUNK_BYTES.
                let slice = unsafe { std::slice::from_raw_parts(h.lpData.0, even) };
                if let Some(cb) = level_cb.as_ref() {
                    cb(normalized_mic_level(slice));
                }
                if live_stream {
                    let _ = tx.send(VoiceEvent::AudioChunk(slice.to_vec()));
                } else {
                    let rms = rms_level(slice);
                    let ptt_forced = hotkey.as_ref().is_some_and(|hk| {
                        hk.is_held(key_down) && !key_down(VK_TAB) && !key_down(VK_F4) && !key_down(VK_ESCAPE)
                    });
                    let threshold = (noise_floor * 2.5).max(VAD_MIN_SPEECH_RMS);
                    let is_speech = ptt_forced || rms >= threshold;

                    if !speaking {
                        // Slowly track ambient noise floor when idle.
                        if rms < threshold {
                            noise_floor = (noise_floor * 0.94 + rms * 0.06).clamp(80.0, 900.0);
                        }
                        if preroll.len() >= VAD_PREROLL_CHUNKS {
                            preroll.pop_front();
                        }
                        preroll.push_back(slice.to_vec());
                        if is_speech {
                            loud_streak += 1;
                            if ptt_forced || loud_streak >= VAD_START_CHUNKS {
                                speaking = true;
                                silence_streak = 0;
                                utt_chunks = 0;
                                utt_bytes = 0;
                                utt_peak = 0;
                                while let Some(old) = preroll.pop_front() {
                                    utt_peak = utt_peak.max(peak_percent(&old));
                                    utt_bytes += old.len();
                                    utt_chunks += 1;
                                    let _ = tx.send(VoiceEvent::AudioChunk(old));
                                }
                            }
                        } else {
                            loud_streak = 0;
                        }
                    } else {
                        utt_peak = utt_peak.max(peak_percent(slice));
                        utt_bytes += even;
                        utt_chunks += 1;
                        let _ = tx.send(VoiceEvent::AudioChunk(slice.to_vec()));
                        if is_speech {
                            silence_streak = 0;
                        } else {
                            silence_streak += 1;
                        }
                        if silence_streak >= VAD_END_SILENCE_CHUNKS || utt_chunks >= VAD_MAX_UTTERANCE_CHUNKS {
                            speaking = false;
                            loud_streak = 0;
                            silence_streak = 0;
                            let secs = utt_bytes as f64 / (SAMPLE_RATE as f64 * 2.0);
                            eprintln!("voice(hands-free): captured {secs:.2}s (peak={utt_peak}%)");
                            let _ = tx.send(VoiceEvent::AudioEnd);
                        }
                    }
                }
            }
            h.dwFlags &= !WHDR_DONE;
            h.dwBytesRecorded = 0;
            unsafe {
                let _ = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
            }
            next_idx = (next_idx + 1) % NUM_BUFFERS;
            progressed = true;
        }
        if !progressed {
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    unsafe {
        let _ = waveInStop(hwi);
        let _ = waveInReset(hwi);
    }
    for h in &mut headers {
        unsafe {
            let _ = waveInUnprepareHeader(hwi, h.as_mut(), hdr_size);
        }
    }
    unsafe {
        let _ = waveInClose(hwi);
    }
}

#[cfg(test)]
mod tests {
    use super::rms_level;

    #[test]
    fn rms_level_measures_silence_and_tone() {
        let silence = vec![0u8; 320];
        assert_eq!(rms_level(&silence), 0.0);

        let mut tone = Vec::with_capacity(320);
        for _ in 0..160 {
            tone.extend_from_slice(&1000i16.to_le_bytes());
        }
        let rms = rms_level(&tone);
        assert!((rms - 1000.0).abs() < 1.0, "expected ~1000, got {rms}");
    }
}
