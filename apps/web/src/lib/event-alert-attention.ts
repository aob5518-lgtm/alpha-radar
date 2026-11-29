export const vibrationPattern = [700, 250, 700, 250, 700, 250, 700];

export function playAlertAudio(
  context: AudioContext,
  volume: number,
  seconds: number,
): (() => void) | null {
  if (context.state !== "running" || volume <= 0 || seconds <= 0) return null;
  const oscillator = context.createOscillator();
  const gain = context.createGain();
  const start = context.currentTime;
  const end = start + seconds;
  oscillator.connect(gain).connect(context.destination);
  oscillator.onended = () => {
    oscillator.disconnect();
    gain.disconnect();
  };
  const amplitude = (volume / 100) * 0.24;
  for (let offset = 0; offset < seconds; offset += 0.34) {
    const note = start + offset;
    const tail = Math.min(note + 0.24, end);
    oscillator.frequency.setValueAtTime(
      offset % 0.68 > 0.25 ? 670 : 1020,
      note,
    );
    gain.gain.setValueAtTime(0, note);
    gain.gain.linearRampToValueAtTime(amplitude, Math.min(note + 0.025, tail));
    gain.gain.linearRampToValueAtTime(0, tail);
  }
  oscillator.start(start);
  oscillator.stop(end);
  return () => {
    const now = context.currentTime;
    gain.gain.cancelScheduledValues(now);
    gain.gain.setValueAtTime(0, now);
    oscillator.stop(Math.min(now, end));
  };
}
