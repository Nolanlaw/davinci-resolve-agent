"""Change one native multicam angle or one clip's volume keys in a Resolve DRP copy."""
import argparse
from io import BytesIO
import json
import math
import os
from pathlib import Path
import struct
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[3]


def one(values, message):
    if len(values) != 1:
        raise ValueError(f"{message} (found {len(values)})")
    return values[0]


class ResolveXmlBuilder(ET.TreeBuilder):
    """Keep comments and processing instructions on both sides of the root."""

    def __init__(self):
        super().__init__(insert_comments=True, insert_pis=True)
        self.depth = 0
        self.before = []
        self.after = []
        self.outside = self.before

    def start(self, tag, attrs):
        self.depth += 1
        return super().start(tag, attrs)

    def end(self, tag):
        node = super().end(tag)
        self.depth -= 1
        if self.depth == 0:
            self.outside = self.after
        return node

    def comment(self, text):
        node = super().comment(text)
        if self.depth == 0:
            self.outside.append(node)
        return node

    def pi(self, target, text):
        node = super().pi(target, text)
        if self.depth == 0:
            self.outside.append(node)
        return node


def parse_xml(archive, info):
    raw = archive.read(info)
    builder = ResolveXmlBuilder()
    try:
        root = ET.fromstring(raw, parser=ET.XMLParser(target=builder))
    except ET.ParseError as error:
        raise ValueError(f"Malformed XML in {info.filename}: {error}") from error
    prefix = raw[:16]
    if prefix.startswith((b"\xff\xfe", b"\xfe\xff")):
        has_declaration = prefix.decode("utf-16", errors="ignore").startswith("<?xml ")
    else:
        has_declaration = prefix.removeprefix(b"\xef\xbb\xbf").startswith(b"<?xml ")
    return root, builder, has_declaration


def serialize_xml(root, builder, has_declaration):
    buffer = BytesIO()
    if has_declaration:
        buffer.write(b"<?xml version='1.0' encoding='utf-8'?>\n")
    for node in (*builder.before, root, *builder.after):
        ET.ElementTree(node).write(buffer, encoding="utf-8", xml_declaration=False)
    return buffer.getvalue()


def scoped_elements(parent, tag):
    """Find elements of a type through container nodes while excluding nested copies."""
    for child in parent:
        if child.tag == tag:
            yield child
        else:
            yield from scoped_elements(child, tag)


def sequence_reference(element):
    return one([node.attrib["DbId"] for node in scoped_elements(element, "Sm2Sequence")
                if node.get("DbId")], "Expected one sequence reference")


def open_sequence(archive, identifier):
    found = []
    for info in archive.infolist():
        if info.filename.startswith("SeqContainer/") and info.filename.endswith(".xml"):
            document = parse_xml(archive, info)
            if any((ref.text or "").strip() == identifier for ref in document[0].iter("Sequence")):
                found.append((info, document))
    return one(found, "Expected one sequence container")


def tracks_of_kind(root, kind):
    track_type = "0" if kind == "Video" else "1"
    return [track for track in scoped_elements(root, "Sm2TiTrack")
            if track.findtext("Type", default="").strip() == track_type]


def find_clip(root, track, kind, start):
    tracks = tracks_of_kind(root, kind)
    if not 1 <= track <= len(tracks):
        raise ValueError(f"{kind} track {track} does not exist")
    items = tracks[track - 1].find("Items")
    clips = [] if items is None else list(scoped_elements(items, f"Sm2Ti{kind}Clip"))
    return one([clip for clip in clips if clip.findtext("Start", default="").strip() == str(start)],
               f"Expected one {kind.lower()} clip at frame {start}")


def set_clip_field(clip, tag, value):
    nodes = clip.findall(tag)
    node = one(nodes, f"Expected one clip field {tag}") if nodes else ET.SubElement(clip, tag)
    node.text = value


def field_index(fields, field, wire):
    return one([index for index, (num, typ, _) in enumerate(fields) if (num, typ) == (field, wire)],
               f"Expected one Resolve protobuf field {field}:{wire}")


def select_angle(archive, media_pool, clip, angle):
    from drpkit import reader
    from drpkit.compose import pbpack, unpack_blob
    import zstandard

    media_ref = clip.findtext("MediaRef")
    multicam = one([node for folder in media_pool for node in folder.iter("Sm2MpMulticamClip")
                    if node.get("DbId") == media_ref and media_ref],
                   "The clip must reference a native multicam item")
    _, (native, _, _) = open_sequence(archive, sequence_reference(multicam))
    angle_ids = [reader.parse_fieldsblob(bytes.fromhex(t.findtext("FieldsBlob", default=""))).get("AngleId")
                 for t in tracks_of_kind(native, "Video")]
    if not 1 <= angle <= len(angle_ids) or any(not value for value in angle_ids) or len(set(angle_ids)) != len(angle_ids):
        raise ValueError(f"Select one native camera from {angle_ids!r}")

    original = clip.findtext("FieldsBlob")
    if not original:
        raise ValueError("The multicam clip is missing its FieldsBlob selector")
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
    set_clip_field(clip, "FieldsBlob", blob.hex())
    return {"previous_angle": angle_ids.index(previous) + 1, "angle": angle}


def set_volume_keys(clip, keys):
    from drpkit import reader
    from drpkit.compose import fades, pack_blob, pbpack, unpack_blob

    if not isinstance(keys, list) or not keys or any(
        not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int
        or type(pair[1]) not in (float, int) or not math.isfinite(pair[1]) or not -100 <= pair[1] <= 15
        for pair in keys
    ):
        raise ValueError("Enter a list of [source frame, dB] pairs with dB between -100 and +15")
    first = int(clip.findtext("In") or 0)
    end = first + int(clip.findtext("Duration", default=""))
    if keys[0][0] < first or keys[-1][0] >= end or any(a[0] >= b[0] for a, b in zip(keys, keys[1:])):
        raise ValueError("Use increasing source frames within this clip's trimmed range")

    original = clip.findtext("EffectFiltersBA")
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
    set_clip_field(clip, "EffectFiltersBA", pack_blob(pbpack(outer)))
    return {"volume_keys": keys}


def is_new_drp(source, output):
    if source.suffix.lower() != ".drp" or output.suffix.lower() != ".drp":
        return False
    source_name = os.path.normcase(source.resolve())
    output_name = os.path.normcase(output.resolve())
    if source_name == output_name:
        return False
    try:
        if source.samefile(output):
            return False
    except FileNotFoundError:
        pass
    return not os.path.lexists(output)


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
    if not is_new_drp(args.source, args.output):
        parser.error("Read an exported .drp and choose a new .drp output")

    sys.path[:0] = [str(ROOT / "upstream/drpkit"), str(ROOT / "runtime/resolve/drpkit-deps")]
    from drpkit._atomic import write_new_file

    with ZipFile(args.source) as archive:
        pool = [parse_xml(archive, info)[0] for info in archive.infolist()
                if info.filename.rsplit("/", 1)[-1] == "MpFolder.xml"]
        timeline = one([node for folder in pool for node in folder.iter("Sm2Timeline")
                        if node.findtext("Name") == args.timeline],
                       f"Expected a single timeline named {args.timeline!r}")
        entry, (root, builder, has_declaration) = open_sequence(archive, sequence_reference(timeline))
        kind = "Video" if args.angle is not None else "Audio"
        clip = find_clip(root, args.track, kind, args.start)
        if args.angle is not None:
            report = select_angle(archive, pool, clip, args.angle)
        else:
            report = set_volume_keys(clip, args.volume_keys)
        edited = serialize_xml(root, builder, has_declaration)
        data = BytesIO()
        with ZipFile(data, "w") as output:
            output.comment = archive.comment
            for info in archive.infolist():
                output.writestr(info, edited if info is entry else archive.read(info))

    write_new_file(args.output, data.getvalue())
    print(json.dumps({"timeline": args.timeline, "track": args.track, "absolute_start": args.start,
                      "output": str(args.output), **report}, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit(str(error))
