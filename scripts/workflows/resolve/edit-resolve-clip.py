"""Change one native multicam angle or one clip's volume keys in a Resolve DRP copy."""
import argparse
from html import unescape
from io import BytesIO
import json
import math
from pathlib import Path
import re
import struct
import sys
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[3]


def one(values, message):
    if len(values) != 1:
        raise ValueError(f"{message} (found {len(values)})")
    return values[0]


def blocks(xml, tag):
    return list(re.finditer(rf'<{tag}\b[^>]*>(.*?)</{tag}>', xml, re.S))


def sequence_id(xml):
    return one(re.findall(r'<Sm2Sequence DbId="([a-f0-9-]+)"', xml), "Expected one sequence reference")


def open_sequence(archive, identifier):
    found = []
    for name in archive.namelist():
        if name.startswith("SeqContainer/") and name.endswith(".xml"):
            document = archive.read(name).decode("utf8")
            if re.search(rf"<Sequence>{re.escape(identifier)}</Sequence>", document):
                found.append((name, document))
    return one(found, "Expected one sequence container")


def clip_on_track(xml, track, kind, start):
    tracks = [item for item in blocks(xml, "Sm2TiTrack")
              if f"<Type>{0 if kind == 'Video' else 1}</Type>" in item[1].split("<Items>", 1)[0]]
    if not 1 <= track <= len(tracks):
        raise ValueError(f"{kind} track {track} does not exist")
    group = tracks[track - 1]
    item = one([c for c in blocks(group[1], f"Sm2Ti{kind}Clip")
                if f"<Start>{start}</Start>" in c[1]], f"Expected one {kind.lower()} clip at frame {start}")
    return group.start(1) + item.start(), group.start(1) + item.end(), item[0]


def field_index(fields, field, wire):
    return one([index for index, (num, typ, _) in enumerate(fields) if (num, typ) == (field, wire)],
               f"Expected one Resolve protobuf field {field}:{wire}")


def select_angle(archive, media_pool, clip, angle):
    from drpkit import reader
    from drpkit.compose import get, pbpack, put, unpack_blob
    import zstandard

    media_ref = get(clip, "MediaRef")
    multicam = one([m[0] for m in blocks(media_pool, "Sm2MpMulticamClip")
                    if m[0].startswith(f'<Sm2MpMulticamClip DbId="{media_ref}">')],
                   "The clip must reference a native multicam item")
    _, native = open_sequence(archive, sequence_id(multicam))
    angle_ids = [reader.parse_fieldsblob(bytes.fromhex(get(t[1], "FieldsBlob"))).get("AngleId")
                 for t in blocks(native, "Sm2TiTrack")
                 if "<Type>0</Type>" in t[1].split("<Items>", 1)[0]]
    if not 1 <= angle <= len(angle_ids) or any(not value for value in angle_ids) or len(set(angle_ids)) != len(angle_ids):
        raise ValueError(f"Select one native camera from {angle_ids!r}")

    original = get(clip, "FieldsBlob")
    fields = reader._pb(unpack_blob(original))
    container = field_index(fields, 1, 2)
    inner = reader._pb(fields[container][2])
    selected = field_index(inner, 3, 2)
    previous = inner[selected][2].decode("utf8")
    if previous not in angle_ids:
        raise ValueError("The saved selector does not match the multicam angle table")
    latest = angle_ids[angle - 1]
    if previous == latest:
        raise ValueError(f"The clip already uses angle {angle}")
    inner[selected] = (3, 2, latest.encode("utf8"))
    fields[container] = (1, 2, pbpack(inner))
    encoded = zstandard.ZstdCompressor().compress(pbpack(fields))
    blob = struct.pack(">II", 2, len(encoded) + 1) + b"\x81" + encoded
    return put(clip, "FieldsBlob", blob.hex()), {"previous_angle": angle_ids.index(previous) + 1, "angle": angle}


def set_volume_keys(clip, keys):
    from drpkit import reader
    from drpkit.compose import fades, get, pack_blob, pbpack, put, unpack_blob

    if not isinstance(keys, list) or not keys or any(
        not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int
        or type(pair[1]) not in (float, int) or not math.isfinite(pair[1]) or not -100 <= pair[1] <= 15
        for pair in keys
    ):
        raise ValueError("Enter a list of [source frame, dB] pairs with dB between -100 and +15")
    first = int(get(clip, "In") or 0)
    end = first + int(get(clip, "Duration"))
    if keys[0][0] < first or keys[-1][0] >= end or any(a[0] >= b[0] for a, b in zip(keys, keys[1:])):
        raise ValueError("Use increasing source frames within this clip's trimmed range")

    original = get(clip, "EffectFiltersBA")
    outer = reader._pb(unpack_blob(original)) if original else []
    fresh = reader._pb(unpack_blob(fades(0, 0, volume_keyframes=keys)))[0]
    indices = [i for i, (num, typ, data) in enumerate(outer)
               if (num, typ) == (1, 2) and (1, 0, 124) in reader._pb(data)]
    if not indices:
        outer.append(fresh)
    else:
        idx = one(indices, "Ambiguous clip gain effect")
        effect = reader._pb(outer[idx][2])
        matches = [i for i, (num, typ, data) in enumerate(effect)
                   if (num, typ) == (9, 2) and data and (1, 0, 95) in reader._pb(data)]
        if matches:
            item = one(matches, "Ambiguous volume parameter")
            volume = [field for field in reader._pb(effect[item][2]) if field[:2] != (10, 2)]
            volume.append((10, 2, reader.encode_keyframes(keys)))
            effect[item] = (9, 2, pbpack(volume))
        else:
            effect.append(next(field for field in reader._pb(fresh[2])
                               if field[:2] == (9, 2) and field[2] and (1, 0, 95) in reader._pb(field[2])))
        outer[idx] = (1, 2, pbpack(effect))
    return put(clip, "EffectFiltersBA", pack_blob(pbpack(outer))), {"volume_keys": keys}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--timeline", required=True)
    parser.add_argument("--track", default=1, type=int)
    parser.add_argument("--start", required=True, type=int, help="Absolute timeline clip start frame")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--angle", type=int, help="One-based multicam angle")
    mode.add_argument("--volume-keys", type=json.loads, help="JSON pairs of source frame and dB")
    args = parser.parse_args()
    if args.source.suffix.lower() != ".drp" or args.output.suffix.lower() != ".drp" or args.output.exists():
        parser.error("Read an exported .drp and choose a new .drp output")

    sys.path[:0] = [str(ROOT / "upstream/drpkit"), str(ROOT / "runtime/resolve/drpkit-deps")]
    from drpkit._atomic import write_new_file
    from drpkit.compose import get

    with ZipFile(args.source) as archive:
        pool = "\n".join(archive.read(n).decode("utf8") for n in archive.namelist() if n.endswith("/MpFolder.xml"))
        timeline = one([m[0] for m in blocks(pool, "Sm2Timeline") if get(m[1], "Name") == args.timeline],
                       f"Expected a single timeline named {args.timeline!r}")
        entry, xml = open_sequence(archive, sequence_id(timeline))
        kind = "Video" if args.angle is not None else "Audio"
        start, end, clip = clip_on_track(xml, args.track, kind, args.start)
        if args.angle is not None:
            change, report = select_angle(archive, pool, clip, args.angle)
        else:
            change, report = set_volume_keys(clip, args.volume_keys)
        edited = (xml[:start] + change + xml[end:]).encode("utf8")
        data = BytesIO()
        with ZipFile(data, "w") as output:
            for info in archive.infolist():
                output.writestr(info, edited if info.filename == entry else archive.read(info))

    write_new_file(args.output, data.getvalue())
    print(json.dumps({"timeline": args.timeline, "track": args.track, "absolute_start": args.start,
                      "output": str(args.output), **report}, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit(str(error))
