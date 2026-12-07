let context: AudioContext | undefined;

export function prepareKodingCompletionSound() {
  if (typeof AudioContext === 'undefined') return;
  try {
    context ??= new AudioContext();
    if (context.state === 'suspended') void context.resume().catch(() => {});
  } catch {
    // Audio may be unavailable on this device.
  }
}

export function playKodingCompletionSound() {
  if (!context || context.state !== 'running') return;
  const audio = context;
  const now = audio.currentTime;
  try {
    for (const [frequency, offset] of [[523.25, 0], [659.25, 0.1]]) {
      const start = now + offset;
      const end = start + 0.16;
      const tone = audio.createOscillator();
      const gain = audio.createGain();
      tone.frequency.value = frequency;
      gain.gain.setValueAtTime(0, start);
      gain.gain.linearRampToValueAtTime(0.08, start + 0.015);
      gain.gain.linearRampToValueAtTime(0, end);
      tone.connect(gain).connect(audio.destination);
      tone.onended = () => { tone.disconnect(); gain.disconnect(); };
      tone.start(start);
      tone.stop(end);
    }
  } catch {
    // Audio device changes should not interrupt response handling.
  }
}
