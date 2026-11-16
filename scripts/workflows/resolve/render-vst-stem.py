"""Render a local VST3 preset to a time-aligned 24-bit PCM stem for Resolve."""
import argparse
import json
from pathlib import Path
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plugin", type=Path, help="VST3 binary on Windows, typically inside Contents/x86_64-win")
    parser.add_argument("--source", type=Path, help="Local WAV stem")
    parser.add_argument("--out", type=Path, help="New WAV path")
    parser.add_argument("--preset", type=Path, help="JSON object mapping parameter name to normalized value in [0,1]")
    parser.add_argument("--list", action="store_true", help="Print the installed plugin's current parameter names")
    args = parser.parse_args()
    from pedalboard import load_plugin
    from pedalboard.io import AudioFile
    import numpy as np

    plugin = load_plugin(str(args.plugin.resolve(strict=True)))
    if args.list:
        print(json.dumps({"plugin": plugin.name, "raw_parameters": {
            name: param.raw_value for name, param in plugin.parameters.items()}}, indent=2))
        return

    if not (args.source and args.out and args.source.suffix.lower() == args.out.suffix.lower() == ".wav"):
        parser.error("Supply a source WAV and a new output WAV")
    source = args.source.resolve(strict=True)
    target = args.out.resolve()
    if target.exists():
        parser.error("The output WAV already exists")
    params = {} if not args.preset else json.loads(args.preset.read_text(encoding="utf-8-sig"))
    if not isinstance(params, dict):
        parser.error("A preset must contain a JSON object")
    for name, value in params.items():
        if name not in plugin.parameters or type(value) not in (int, float) or not 0 <= value <= 1:
            parser.error(f"Invalid normalized plugin parameter: {name}")
        plugin.parameters[name].raw_value = value

    target.parent.mkdir(parents=True, exist_ok=True)
    peak = 0.0
    total = 0
    with tempfile.TemporaryDirectory(prefix="vst-stem-", dir=target.parent) as temp:
        staging = Path(temp) / target.name
        with AudioFile(str(source), "r") as reader:
            if reader.samplerate != 48000 or reader.num_channels != 2:
                parser.error("Use a 48 kHz stereo WAV source stem")
            remaining = int(reader.frames)
            with AudioFile(str(staging), "w", reader.samplerate, 2, bit_depth=24) as writer:
                while remaining > 0:
                    samples = reader.read(min(remaining, int(reader.samplerate) * 10))
                    if samples.shape[1] == 0:
                        break
                    result = plugin(samples, reader.samplerate, reset=not total)
                    if result.shape != samples.shape or not np.isfinite(result).all():
                        raise ValueError("Output channel count or sample count differs from source")
                    peak = max(peak, float(np.max(np.abs(result))))
                    if peak > 1:
                        raise ValueError(f"Plugin output clips at {peak:.5f} FS. Adjust source gain or preset.")
                    writer.write(result)
                    total += result.shape[1]
                    remaining -= result.shape[1]
            if remaining or total != reader.frames or not total:
                raise ValueError("The processor did not produce every input sample")
        if target.exists():
            raise FileExistsError(target)
        staging.rename(target)
    print(json.dumps({"output": str(target), "plugin": plugin.name, "samples": total, "peak": peak,
                      "parameters": {name: plugin.parameters[name].raw_value for name in params}}, indent=2))


if __name__ == "__main__":
    main()
