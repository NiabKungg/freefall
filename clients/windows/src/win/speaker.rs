//! Low-latency Windows audio playback (`waveOut`) for incoming 24 kHz 16-bit
//! mono PCM agent voice frames (`MediaKind::VoiceOut`) in Live Mode.

use std::collections::VecDeque;
use std::sync::mpsc::{Receiver, Sender, channel};
use std::thread::JoinHandle;
use std::time::Duration;

use windows::Win32::Media::Audio::{
    CALLBACK_NULL, HWAVEOUT, WAVE_FORMAT_PCM, WAVE_MAPPER, WAVEFORMATEX, WAVEHDR, WHDR_DONE, waveOutClose,
    waveOutOpen, waveOutPrepareHeader, waveOutReset, waveOutUnprepareHeader, waveOutWrite,
};

const SAMPLE_RATE: u32 = 24_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;

enum Msg {
    Play(Vec<u8>),
    Stop,
}

pub struct Speaker {
    tx: Sender<Msg>,
    handle: Option<JoinHandle<()>>,
}

impl Speaker {
    pub fn start() -> Self {
        let (tx, rx) = channel::<Msg>();
        let handle = std::thread::Builder::new()
            .name("freefall-speaker".into())
            .spawn(move || speaker_loop(rx))
            .ok();
        Speaker { tx, handle }
    }

    pub fn play(&self, pcm16_24k: &[u8]) {
        if !pcm16_24k.is_empty() {
            let _ = self.tx.send(Msg::Play(pcm16_24k.to_vec()));
        }
    }
}

impl Drop for Speaker {
    fn drop(&mut self) {
        let _ = self.tx.send(Msg::Stop);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

struct InFlight {
    _buf: Box<[u8]>,
    hdr: Box<WAVEHDR>,
}

fn speaker_loop(rx: Receiver<Msg>) {
    let format = WAVEFORMATEX {
        wFormatTag: WAVE_FORMAT_PCM as u16,
        nChannels: CHANNELS,
        nSamplesPerSec: SAMPLE_RATE,
        nAvgBytesPerSec: SAMPLE_RATE * (CHANNELS as u32) * (BITS_PER_SAMPLE as u32 / 8),
        nBlockAlign: CHANNELS * (BITS_PER_SAMPLE / 8),
        wBitsPerSample: BITS_PER_SAMPLE,
        cbSize: 0,
    };
    let mut hwo = HWAVEOUT::default();
    let rc = unsafe { waveOutOpen(Some(&mut hwo), WAVE_MAPPER, &format, None, None, CALLBACK_NULL) };
    if rc != 0 {
        eprintln!("speaker: waveOutOpen failed (code {rc})");
        return;
    }

    let hdr_size = std::mem::size_of::<WAVEHDR>() as u32;
    let mut inflight: VecDeque<InFlight> = VecDeque::new();

    let reclaim = |hwo: HWAVEOUT, q: &mut VecDeque<InFlight>| {
        while let Some(front) = q.front() {
            if (front.hdr.dwFlags & WHDR_DONE) == 0 {
                break;
            }
            if let Some(mut item) = q.pop_front() {
                unsafe {
                    let _ = waveOutUnprepareHeader(hwo, item.hdr.as_mut(), hdr_size);
                }
            }
        }
    };

    loop {
        reclaim(hwo, &mut inflight);
        match rx.recv_timeout(Duration::from_millis(40)) {
            Ok(Msg::Play(bytes)) => {
                let even = bytes.len() & !1;
                if even == 0 {
                    continue;
                }
                let mut buf = bytes[..even].to_vec().into_boxed_slice();
                let mut hdr = Box::new(WAVEHDR {
                    lpData: windows::core::PSTR(buf.as_mut_ptr()),
                    dwBufferLength: even as u32,
                    ..Default::default()
                });
                let ok = unsafe {
                    waveOutPrepareHeader(hwo, hdr.as_mut(), hdr_size) == 0
                        && waveOutWrite(hwo, hdr.as_mut(), hdr_size) == 0
                };
                if ok {
                    inflight.push_back(InFlight { _buf: buf, hdr });
                } else {
                    unsafe {
                        let _ = waveOutUnprepareHeader(hwo, hdr.as_mut(), hdr_size);
                    }
                }
            }
            Ok(Msg::Stop) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {}
        }
    }

    unsafe {
        let _ = waveOutReset(hwo);
    }
    while let Some(mut item) = inflight.pop_front() {
        unsafe {
            let _ = waveOutUnprepareHeader(hwo, item.hdr.as_mut(), hdr_size);
        }
    }
    unsafe {
        let _ = waveOutClose(hwo);
    }
}
