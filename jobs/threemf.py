"""Reading an uploaded OrcaSlicer project (.3mf) used as a slicer template.

A .3mf is a zip archive. One saved as a project by OrcaSlicer (or Bambu Studio)
holds its machine, process and filament settings in
`Metadata/project_settings.config`, a JSON object; that file is what makes a
.3mf usable as a template. `strip_models` makes the settings-only copy that is
stored, and `build_job_project` puts a job's .stl into it for slicing. No
Django models are imported here, so `jobs/models.py` can use this module.
"""
import io
import json
import math
import re
import struct
import zipfile
from typing import NamedTuple
from xml.sax.saxutils import quoteattr

from django.core.exceptions import ValidationError
from django.template.defaultfilters import filesizeformat

SETTINGS_MEMBER = 'Metadata/project_settings.config'
MODEL_MEMBER = '3D/3dmodel.model'
# The <metadata> elements come before the mesh, so the start of the model
# file is enough to find which program saved the project.
MODEL_HEAD_BYTES = 64 * 1024
APPLICATION_RE = re.compile(rb'<metadata\s+name="Application"\s*>\s*([^<]{1,100}?)\s*</metadata>')
MAX_TEMPLATE_BYTES = 50 * 1024 * 1024
# The settings file is a few hundred kB; anything far larger is not one.
MAX_SETTINGS_BYTES = 5 * 1024 * 1024


class Presets(NamedTuple):
    """What a template was saved with, for showing to teachers: the preset
    names, and the program that saved it (e.g. "OrcaSlicer-2.5.1"). OrcaSlicer
    refuses to slice a project saved by a newer version than itself."""
    machine: str = ''
    process: str = ''
    filaments: tuple = ()
    saved_with: str = ''


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _saved_with(archive):
    try:
        with archive.open(MODEL_MEMBER) as model:
            head = model.read(MODEL_HEAD_BYTES)
    except KeyError:
        return ''
    match = APPLICATION_RE.search(head)
    return match.group(1).decode('utf-8', 'replace') if match else ''


def read_presets(file):
    """The Presets named in an OrcaSlicer project .3mf.

    `file` is any seekable binary file (an upload or a stored FieldFile); it is
    left at its start. Raises ValidationError if it is not a .3mf project with
    slicer settings.
    """
    if file.size > MAX_TEMPLATE_BYTES:
        raise ValidationError(
            'This file is %(size)s; a template can be at most %(limit)s.',
            code='too_large',
            params={
                'size': filesizeformat(file.size),
                'limit': filesizeformat(MAX_TEMPLATE_BYTES),
            },
        )
    try:
        file.seek(0)
        with zipfile.ZipFile(file) as archive:
            try:
                info = archive.getinfo(SETTINGS_MEMBER)
            except KeyError:
                raise ValidationError(
                    'This .3mf has no slicer settings in it. In OrcaSlicer, set up the '
                    'printer, filament and process, then use File > Save Project As.',
                    code='no_settings',
                ) from None
            if info.file_size > MAX_SETTINGS_BYTES:
                raise ValidationError(
                    'The slicer settings in this .3mf are too large to read.',
                    code='settings_too_large',
                )
            settings = json.loads(archive.read(info))
            saved_with = _saved_with(archive)
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise ValidationError(
            'This is not a valid .3mf project file.', code='not_a_project',
        ) from exc
    finally:
        file.seek(0)

    if not isinstance(settings, dict):
        raise ValidationError('This is not a valid .3mf project file.', code='not_a_project')
    filaments = settings.get('filament_settings_id')
    if isinstance(filaments, str):
        filaments = [filaments]
    elif not isinstance(filaments, list):
        filaments = []
    return Presets(
        machine=_text(settings.get('printer_settings_id')),
        process=_text(settings.get('print_settings_id')),
        filaments=tuple(name for name in map(_text, filaments) if name),
        saved_with=saved_with,
    )


def validate_slicer_template(file):
    """Model field validator: `file` must be an OrcaSlicer project .3mf."""
    read_presets(file)


# What is kept from a template: its settings files, unchanged. Everything
# else (meshes, thumbnails, plate previews, per-object settings) belongs to
# whatever was on its plate.
KEEP_MEMBER_RE = re.compile(r'^Metadata/(project_settings|slice_info|[a-z]+_settings_\d+)\.config$')
# The model file's header lines that say which program and version saved it.
KEEP_METADATA_RE = re.compile(
    rb'<metadata\s+name="(?:Application|OrcaSlicer|BambuStudio:3mfVersion)"\s*>[^<]{0,100}</metadata>'
)

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
    ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
    ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
    ' <Default Extension="png" ContentType="image/png"/>\n'
    ' <Default Extension="gcode" ContentType="text/x.gcode"/>\n'
    '</Types>\n'
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
    ' <Relationship Target="/{target}" Id="rel-1" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
    '</Relationships>\n'
)
MODEL_HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<model unit="millimeter" xml:lang="en-US" '
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
    'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
    'requiredextensions="p">\n'
)
MODEL_SETTINGS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<config>\n'
    '{objects}'
    '  <plate>\n'
    '    <metadata key="plater_id" value="1"/>\n'
    '    <metadata key="plater_name" value=""/>\n'
    '    <metadata key="locked" value="false"/>\n'
    '{instances}'
    '  </plate>\n'
    '</config>\n'
)
# Where build_job_project puts the job's mesh, as OrcaSlicer does.
OBJECT_MEMBER = '3D/Objects/object_1.model'


def _read_template(file):
    """The parts of the project .3mf `file` that a template keeps: the
    "saved by" metadata lines, the settings files as (name, bytes), and the
    parsed project settings. `file` is left at its start."""
    try:
        file.seek(0)
        with zipfile.ZipFile(file) as archive:
            names = archive.namelist()
            head = b''
            if MODEL_MEMBER in names:
                with archive.open(MODEL_MEMBER) as model:
                    head = model.read(MODEL_HEAD_BYTES).split(b'<resources', 1)[0]
            metadata = ''.join(
                ' %s\n' % m.group(0).decode('utf-8', 'replace')
                for m in KEEP_METADATA_RE.finditer(head)
            )
            members = [(name, archive.read(name)) for name in names if KEEP_MEMBER_RE.match(name)]
    finally:
        file.seek(0)
    try:
        settings = json.loads(dict(members).get(SETTINGS_MEMBER, b'{}'))
    except ValueError:
        settings = {}
    return metadata, members, settings if isinstance(settings, dict) else {}


def _write_project(out, metadata, members, resources='', build='', objects='',
                   instances='', mesh=None):
    """Write a project .3mf to `out` (a path or a binary file). `mesh` is the
    text of OBJECT_MEMBER, if the project has an object."""
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as project:
        project.writestr('[Content_Types].xml', CONTENT_TYPES)
        project.writestr('_rels/.rels', RELS.format(target=MODEL_MEMBER))
        project.writestr(MODEL_MEMBER, (
            f'{MODEL_HEADER}{metadata}'
            f' <resources>\n{resources} </resources>\n <build>\n{build} </build>\n</model>\n'
        ))
        project.writestr('Metadata/model_settings.config', MODEL_SETTINGS.format(
            objects=objects, instances=instances))
        if mesh is not None:
            project.writestr('3D/_rels/3dmodel.model.rels', RELS.format(target=OBJECT_MEMBER))
            project.writestr(OBJECT_MEMBER, mesh)
        for name, data in members:
            project.writestr(name, data)


def strip_models(file):
    """A settings-only copy (bytes) of the project .3mf `file`.

    This is what is stored for a template: anything left on its plate would
    otherwise be printed with every job, so the models, thumbnails and plate
    previews are dropped and only the settings files are kept, unchanged. The
    line saying which program saved the project is kept too, since OrcaSlicer
    reads its settings differently for old projects. OrcaSlicer's command line
    won't load a project with nothing in it, so jobs are sliced from
    `build_job_project`, not from this. `file` must already have passed
    `read_presets`; it is left at its start.
    """
    out = io.BytesIO()
    metadata, members, _settings = _read_template(file)
    _write_project(out, metadata, members)
    return out.getvalue()


class BadModel(ValueError):
    pass


STL_HEADER_BYTES = 84
# One binary .stl triangle: normal (skipped), 3 corners, attribute (skipped).
STL_TRIANGLE = struct.Struct('<12x9f2x')
ASCII_VERTEX_RE = re.compile(rb'vertex\s+(\S+)\s+(\S+)\s+(\S+)')


def read_stl(data):
    """The mesh in the .stl `data` (bytes): a list of (x, y, z) vertices and
    a list of (a, b, c) triangles indexing it. Repeated vertices are merged,
    as OrcaSlicer does when it loads an .stl, and triangles with two equal
    corners dropped. Raises BadModel."""
    count = int.from_bytes(data[80:84], 'little') if len(data) >= STL_HEADER_BYTES else -1
    binary_size = STL_HEADER_BYTES + count * STL_TRIANGLE.size
    if count >= 0 and (len(data) == binary_size
                       or (len(data) > binary_size and not data.lstrip().startswith(b'solid'))):
        corners = [
            corner
            for values in STL_TRIANGLE.iter_unpack(data[STL_HEADER_BYTES:binary_size])
            for corner in (values[0:3], values[3:6], values[6:9])
        ]
    else:
        try:
            corners = [tuple(map(float, m.groups())) for m in ASCII_VERTEX_RE.finditer(data)]
        except ValueError:
            raise BadModel('The .stl file has a coordinate that is not a number.') from None
        corners = corners[:len(corners) // 3 * 3]

    index = {}
    vertices = []
    triangles = []
    for i in range(0, len(corners), 3):
        triangle = corners[i:i + 3]
        if len(set(triangle)) < 3:
            continue
        for corner in triangle:
            if corner not in index:
                if not all(map(math.isfinite, corner)):
                    raise BadModel('The .stl file has a coordinate that is not a number.')
                index[corner] = len(vertices)
                vertices.append(corner)
        triangles.append(tuple(index[corner] for corner in triangle))
    if not triangles:
        raise BadModel('The .stl file has no triangles in it (it may be empty or not an .stl).')
    return vertices, triangles


def _bed_center(settings):
    """The middle of the template's printable area, from `printable_area`
    ("0x0", "256x0", ...); the middle of a 256 mm bed if it can't be read."""
    try:
        xs, ys = zip(*(map(float, p.split('x')) for p in settings['printable_area']))
        return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    except (KeyError, TypeError, ValueError, AttributeError):
        return 128.0, 128.0


def _number(value):
    return format(value, '.9g')


# Project settings that turn on supports for a job (Job.supports). Tree
# supports come off cleaner and use less filament than normal ones; "(auto)"
# puts them under every overhang steeper than the threshold.
SUPPORT_SETTINGS = {
    'enable_support': '1',
    'support_type': 'tree(auto)',
}
# ... and a brim (Job.brim): a 5 mm skirt of extra first layer around the
# outside that keeps tall or small-based models from being knocked loose.
BRIM_SETTINGS = {
    'brim_type': 'outer_only',
    'brim_width': '5',
}


def build_job_project(template_file, stl_data, name, out, overrides=None):
    """Write to `out` (a path or a binary file) the project OrcaSlicer slices
    for a job: the template's settings, as `strip_models` keeps them, with
    the .stl `stl_data` on the plate as one object called `name`, in the
    middle of the bed. It is laid out the way OrcaSlicer saves a project with
    one .stl in it. `overrides` (setting name -> value, e.g.
    SUPPORT_SETTINGS) replace the template's project settings. Raises
    BadModel if the .stl can't be read."""
    vertices, triangles = read_stl(stl_data)
    metadata, members, settings = _read_template(template_file)
    if overrides:
        settings = {**settings, **overrides}
        data = json.dumps(settings, indent=4).encode()
        members = [(n, d) for n, d in members if n != SETTINGS_MEMBER] + [(SETTINGS_MEMBER, data)]

    lows = [min(v[axis] for v in vertices) for axis in range(3)]
    highs = [max(v[axis] for v in vertices) for axis in range(3)]
    middle = [(lo + hi) / 2 for lo, hi in zip(lows, highs)]
    bed_x, bed_y = _bed_center(settings)

    # The mesh is stored around its own middle and placed on the bed by the
    # build item, as OrcaSlicer does.
    mesh = [
        MODEL_HEADER,
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
        ' <resources>\n  <object id="1" type="model">\n   <mesh>\n    <vertices>\n',
    ]
    mesh.extend(
        '     <vertex x="%s" y="%s" z="%s"/>\n'
        % (_number(x - middle[0]), _number(y - middle[1]), _number(z - middle[2]))
        for x, y, z in vertices
    )
    mesh.append('    </vertices>\n    <triangles>\n')
    mesh.extend('     <triangle v1="%d" v2="%d" v3="%d"/>\n' % t for t in triangles)
    mesh.append('    </triangles>\n   </mesh>\n  </object>\n </resources>\n <build/>\n</model>\n')

    quoted = quoteattr(name)
    _write_project(
        out, metadata, members,
        resources=(
            '  <object id="2" type="model">\n   <components>\n'
            f'    <component p:path="/{OBJECT_MEMBER}" objectid="1" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
            '   </components>\n  </object>\n'
        ),
        build=(
            '  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 %s %s %s" printable="1"/>\n'
            % (_number(bed_x), _number(bed_y), _number(highs[2] - middle[2]))
        ),
        objects=(
            '  <object id="2">\n'
            f'    <metadata key="name" value={quoted}/>\n'
            '    <metadata key="extruder" value="1"/>\n'
            '    <part id="1" subtype="normal_part">\n'
            f'      <metadata key="name" value={quoted}/>\n'
            '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
            '    </part>\n'
            '  </object>\n'
        ),
        instances=(
            '    <model_instance>\n'
            '      <metadata key="object_id" value="2"/>\n'
            '      <metadata key="instance_id" value="0"/>\n'
            '    </model_instance>\n'
        ),
        mesh=''.join(mesh),
    )


# What OrcaSlicer writes into a sliced .gcode.3mf: per plate, the estimated
# print time ("prediction", seconds) and filament weight ("weight", grams) in
# slice_info.config, and a picture of the plate.
SLICE_INFO_MEMBER = 'Metadata/slice_info.config'
SLICE_INFO_RE = re.compile(rb'<metadata\s+key="(prediction|weight)"\s+value="([\d.]+)"')
PLATE_PICTURE_MEMBER = 'Metadata/plate_1.png'
MAX_PICTURE_BYTES = 2 * 1024 * 1024


class Estimate(NamedTuple):
    seconds: int | None = None
    grams: float | None = None


def _member(file, name, limit):
    """The bytes of one member of a zip (`file`: a path or binary file), or
    None if it is missing, too large or not a zip."""
    try:
        with zipfile.ZipFile(file) as archive:
            info = archive.getinfo(name)
            return archive.read(info) if info.file_size <= limit else None
    except (KeyError, zipfile.BadZipFile, OSError):
        return None


def read_estimate(file):
    """The slicer's Estimate for a sliced .gcode.3mf (summed over its plates);
    None values if it gives none."""
    totals = {}
    for key, value in SLICE_INFO_RE.findall(_member(file, SLICE_INFO_MEMBER, MAX_SETTINGS_BYTES) or b''):
        totals[key] = totals.get(key, 0) + float(value)
    seconds = totals.get(b'prediction')
    return Estimate(round(seconds) if seconds is not None else None, totals.get(b'weight'))


def read_plate_picture(file):
    """The PNG of the first plate in a sliced .gcode.3mf, or None."""
    return _member(file, PLATE_PICTURE_MEMBER, MAX_PICTURE_BYTES)
