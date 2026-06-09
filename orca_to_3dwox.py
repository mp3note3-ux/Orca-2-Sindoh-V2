#!/usr/bin/env python3
"""Convert Orca Slicer G-code to Sindoh 3DWOX compatible format.

Usage as Orca Slicer post-processing script:
  Configure in OrcaSlicer → Process Settings → Others → Post Processing Scripts:
  "C:\\path\\to\\python.exe" "C:\\VScode\\Personal project\\orca to 3dwox\\orca_to_3dwox.py"

Usage from command line:
  python orca_to_3dwox.py input.gcode [-o output.gcode] [--z-offset -0.15]
"""

import argparse
import base64
import os
import re
import sys
from pathlib import Path

# =============================================================================
# USER CONFIGURATION — edit these for your printer
# These are used when running as a post-processing script (no CLI args).
# =============================================================================
PRINTER_MODEL = "F1 ECO"
MATERIAL = "PLA"
Z_OFFSET = -0.15
# =============================================================================


def parse_orca_gcode(filepath):
    """Parse Orca G-code file into structured sections."""
    with open(filepath, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    sections = {
        'thumbnail_300': [],
        'body_lines': [],
        'config': {},
        'stats': {},
        'total_layers': 0,
    }

    # First pass: extract config block and stats (at end of file)
    in_config = False
    for raw_line in lines:
        line = raw_line.rstrip('\n').rstrip('\r')

        if '; CONFIG_BLOCK_START' in line:
            in_config = True
            continue
        if '; CONFIG_BLOCK_END' in line:
            in_config = False
            continue
        if in_config:
            m = re.match(r'^;\s*(\S+)\s*=\s*(.*)', line)
            if m:
                sections['config'][m.group(1)] = m.group(2).strip()
            continue

        if '; filament used [mm]' in line:
            m = re.match(r'^;\s*filament used \[mm\]\s*=\s*([\d.]+)', line)
            if m:
                sections['stats']['filament_mm'] = float(m.group(1))
        if '; filament used [g]' in line:
            m = re.match(r'^;\s*filament used \[g\]\s*=\s*([\d.]+)', line)
            if m:
                sections['stats']['filament_g'] = float(m.group(1))
        if '; total layers count' in line:
            m = re.match(r'^;\s*total layers count\s*=\s*(\d+)', line)
            if m:
                sections['stats']['total_layers'] = int(m.group(1))
        if '; estimated printing time' in line:
            m = re.match(r'^;\s*estimated printing time \(normal mode\)\s*=\s*(.*)', line)
            if m:
                sections['stats']['estimated_time'] = m.group(1).strip()

    # Second pass: extract thumbnail and body
    i = 0
    in_thumbnail_300 = False
    in_executable = False
    first_layer_found = False

    while i < len(lines):
        line = lines[i].rstrip('\n').rstrip('\r')

        # Thumbnail extraction (300x300)
        if '; thumbnail begin 300x300' in line:
            in_thumbnail_300 = True
            i += 1
            continue
        if in_thumbnail_300:
            if '; thumbnail end' in line:
                in_thumbnail_300 = False
                i += 1
                continue
            stripped = line.lstrip('; ').strip()
            if stripped:
                sections['thumbnail_300'].append(stripped)
            i += 1
            continue

        # Executable block detection
        if '; EXECUTABLE_BLOCK_START' in line:
            in_executable = True
            i += 1
            continue
        if '; EXECUTABLE_BLOCK_END' in line:
            in_executable = False
            i += 1
            continue

        # Body collection: between first LAYER_CHANGE and end gcode
        if in_executable:
            if ';LAYER_CHANGE' in line and not first_layer_found:
                first_layer_found = True

            if first_layer_found:
                # Stop at end gcode marker
                if line.strip() == ';TYPE:Custom' and i + 1 < len(lines) and '; filament end gcode' in lines[i + 1]:
                    break
                if '; filament end gcode' in line:
                    break
                sections['body_lines'].append(line)

        i += 1

    # Count layers
    sections['total_layers'] = sum(1 for l in sections['body_lines'] if ';LAYER_CHANGE' in l)

    return sections


def extract_config_value(config, key, default=''):
    """Get a value from config dict with a default."""
    return config.get(key, default)


def parse_estimated_time(time_str):
    """Parse '2h 33m 21s' format to total seconds and formatted string."""
    hours, minutes, seconds = 0, 0, 0
    m = re.search(r'(\d+)h', time_str)
    if m:
        hours = int(m.group(1))
    m = re.search(r'(\d+)m', time_str)
    if m:
        minutes = int(m.group(1))
    m = re.search(r'(\d+)s', time_str)
    if m:
        seconds = int(m.group(1))
    return f"{hours:04d}:{minutes:02d}:{seconds:02d}"


def calculate_dimensions(body_lines):
    """Calculate bounding box from G0/G1 moves."""
    x_vals, y_vals, z_vals = [], [], []
    for line in body_lines:
        if not line.startswith(('G0 ', 'G1 ', 'G0\t', 'G1\t')):
            stripped = line.lstrip()
            if not stripped.startswith(('G0 ', 'G1 ', 'G0\t', 'G1\t')):
                continue
            line = stripped

        xm = re.search(r'X([\d.]+)', line)
        ym = re.search(r'Y([\d.]+)', line)
        zm = re.search(r'Z([\d.]+)', line)
        if xm:
            x_vals.append(float(xm.group(1)))
        if ym:
            y_vals.append(float(ym.group(1)))
        if zm:
            z_vals.append(float(zm.group(1)))

    if not x_vals or not y_vals or not z_vals:
        return {'x': 0, 'y': 0, 'z': 0, 'cx': 75, 'cy': 75}

    x_min, x_max = min(x_vals), max(x_vals)
    y_min, y_max = min(y_vals), max(y_vals)
    z_max = max(z_vals)

    return {
        'x': round(x_max - x_min, 1),
        'y': round(y_max - y_min, 1),
        'z': round(z_max, 1),
        'cx': round((x_min + x_max) / 2),
        'cy': round((y_min + y_max) / 2),
    }


def convert_thumbnail(base64_lines):
    """Convert thumbnail data to 3DWOX ;IMAGE format."""
    full_data = ''.join(base64_lines)
    chunk_size = 76
    chunks = [full_data[i:i + chunk_size] for i in range(0, len(full_data), chunk_size)]
    total = len(chunks)
    return [f';IMAGE[{i + 1}/{total}] {chunk}' for i, chunk in enumerate(chunks)]


def generate_header(config, _stats):
    """Generate 3DWOX settings header block."""
    nozzle_temp = extract_config_value(config, 'nozzle_temperature', '200')
    bed_temp = extract_config_value(config, 'hot_plate_temp', '60')
    layer_height = extract_config_value(config, 'layer_height', '0.2')
    initial_layer_height = extract_config_value(config, 'initial_layer_print_height', '0.2')
    retraction_length = extract_config_value(config, 'retraction_length', '6.0')
    retraction_speed = extract_config_value(config, 'retraction_speed', '30')
    infill_density = extract_config_value(config, 'sparse_infill_density', '15%').rstrip('%')
    wall_loops = extract_config_value(config, 'wall_loops', '3')
    nozzle_diameter = extract_config_value(config, 'nozzle_diameter', '0.4')
    travel_speed = extract_config_value(config, 'travel_speed', '150')
    print_speed = extract_config_value(config, 'inner_wall_speed', '35')
    outer_wall_speed = extract_config_value(config, 'outer_wall_speed', '35')
    inner_wall_speed = extract_config_value(config, 'inner_wall_speed', '35')
    infill_speed = extract_config_value(config, 'sparse_infill_speed', '35')
    top_bottom_speed = extract_config_value(config, 'internal_solid_infill_speed', '35')
    initial_layer_speed = extract_config_value(config, 'initial_layer_speed', '10')
    filament_material = extract_config_value(config, 'filament_type', 'PLA')
    fan_max = extract_config_value(config, 'fan_max_speed', '100')
    fan_min = extract_config_value(config, 'fan_min_speed', '100')
    top_layers = extract_config_value(config, 'top_shell_layers', '4')
    wall_width = float(nozzle_diameter) * int(wall_loops)

    lines = [
        '',
        ';3DWOX Desktop Version : 1.6.3220.0',
        '',
        '',
        ';[Cartridge_Number] : <0>',
        ';-----------------------------------------',
        f';profile_name(string): Sindoh {filament_material}',
        f';filament_material(string): {filament_material}',
        ';filament_diameter(mm): 1.75',
        f';layer_height(mm): {layer_height}',
        f';initial_layer_height(mm): {initial_layer_height}',
        ';initial_layer_width_factor(%): 200',
        ';wall_width_factor(%): 100',
        ';infill_width_factor(%): 100',
        ';top_bottom_width_factor(%): 100',
        ';z_offset_raft(mm): 0.00',
        ';z_offset_except_raft(mm): 0.00',
        f';wall_thickness(mm): {wall_width:.2f}',
        f';top_bottom_thickness(mm): {float(layer_height) * int(top_layers):.2f}',
        ';solid_top(0=False,1=True): 1',
        ';solid_bottom(0=False,1=True): 1',
        ';wall_printing_direction(0=OutsideToInside,1=InsideToOutside): 1',
        f';print_temperature(C): {nozzle_temp}',
        f';print_bed_temperature(C): {bed_temp}',
        ';temperature_layer_setting_enabled(0=Disable,1=Enable): 0',
        ';overall_flow_control_enabled(0=False,1=True): 1',
        ';overall_flow(%): 100',
        ';initial_layer_flow(%): 100',
        ';infill_flow(%): 100',
        ';outer_wall_flow(%): 100',
        ';inner_wall_flow(%): 100',
        ';top_bottom_flow(%): 100',
        ';support_main_cartridge_index(index): 0',
        ';support_placement(0=None,1=Touching_buildplate,2=Everywhere): 2',
        ';support_main_pattern(0=Grid,1=Line,2=Zigzag): 2',
        ';support_angle(deg): 60.00',
        ';support_infill_density(%): 20',
        ';support_xy_distance(mm): 0.80',
        ';support_z_distance(mm): 0.25',
        ';support_main_flow(%): 100',
        ';support_horizontal_expansion(mm): 0.80',
        ';support_main_speed(mm/s): 40.00',
        ';support_main_width_factor(%): 100',
        ';support_interface_enabled(0=False,1=True): 1',
        ';support_interface_pattern(0=Lines,1=Concentric): 0',
        ';support_interface_roof_layers_count(EA): 3',
        ';support_interface_roof_width_factor(%): 100',
        ';support_interface_roof_flow(%): 100',
        ';support_interface_roof_speed(mm/s): 40.00',
        ';support_interface_floor_layers_count(EA): 3',
        ';support_interface_floor_width_factor(%): 100',
        ';support_interface_floor_flow(%): 100',
        ';support_interface_floor_speed(mm/s): 40.00',
        ';platform_adhesion(0=None,1=Skirt,2=Brim,3=Raft): 0',
        ';adhesion_cartridge_index(index): 0',
        ';skirt_line_count(EA): 1',
        ';skirt_gap(mm): 3.00',
        ';skirt_minimal_length(mm): 150.00',
        ';brim_line_count(EA): 10',
        ';raft_margin(mm): 2.00',
        ';raft_line_spacing(mm): 3.00',
        ';raft_airgap_all(mm): 0.00',
        ';raft_airgap_initial_layer(mm): 0.25',
        f';infill_density(%): {infill_density}',
        ';infill_overlap(%): 15',
        ';infill_pattern(0=Automatic,1=Grid,2=Lines,3=Concentric,4=Crystal(I),5=Crystal(II)): 0',
        ';infill_before_wall(0=False,1=True): 0',
        ';skin_outline(0=False,1=True): 0',
        ';skin_type(0=Line,1=Concentric): 0',
        f';print_speed(mm/s): {print_speed}',
        f';initial_layer_speed(mm/s): {initial_layer_speed}',
        f';outer_wall_speed(mm/s): {outer_wall_speed}',
        f';inner_wall_speed(mm/s): {inner_wall_speed}',
        f';infill_speed(mm/s): {infill_speed}',
        f';top_bottom_speed(mm/s): {top_bottom_speed}',
        f';travel_speed(mm/s): {travel_speed}',
        ';slower_layers_count(EA): 4',
        ';retraction_enable(0=Disable,1=Enable): 1',
        f';retraction_speed(mm/s): {retraction_speed}',
        f';retraction_amount(mm): {retraction_length}',
        ';retraction_min_travel(mm): 1.50',
        ';retraction_combing(0=Off,1=All,2=No_Skin): 1',
        ';retraction_minimal_extrusion(mm): 0.02',
        ';retraction_hop(mm): 0.00',
        ';cool_min_layer_time(sec): 5.00',
        ';fan_enabled(0=False,1=True): 1',
        ';fan_full_height(mm): 0.60',
        f';fan_speed_regular(%): {fan_min}',
        f';fan_speed_max(%): {fan_max}',
        ';cool_min_feedrate(%): 10.00',
        ';spiralize(0=False,1=True): 0',
        ';bed_type(0=N/A,1=SIDE_A,2=SIDE_B): 0',
        ';object_sink(mm): 0.00',
    ]
    return lines


def generate_metadata(config, stats, dimensions, input_filename, printer_model):
    """Generate 3DWOX metadata block."""
    filename_b64 = base64.b64encode(
        Path(input_filename).stem.encode('utf-8')
    ).decode('utf-8')

    time_str = parse_estimated_time(stats.get('estimated_time', '0h 0m 0s'))
    filament_mm = int(stats.get('filament_mm', 0))
    filament_g = stats.get('filament_g', 0)
    total_layers = stats.get('total_layers', 0)
    material = extract_config_value(config, 'filament_type', 'PLA')

    lines = [
        f';FILENAME[1/1] {filename_b64}',
        '',
        f';PRINTER_MODEL: [{printer_model}]',
        f';ESTIMATION_TIME: [{time_str}]',
        '',
        f';DIMENSION: [{dimensions["x"]:.1f}:{dimensions["y"]:.1f}:{dimensions["z"]:.1f}]',
        f';LOCATION: [{dimensions["cx"]}:{dimensions["cy"]}]',
        f';OPERATINGZONE: [{int(dimensions["x"] + 1)}:{int(dimensions["y"] + 1)}:{int(dimensions["z"])}]',
        '',
        ';CARTRIDGE_COUNT_TOTAL: [1]',
        ';USEDNOZZLE: [1]',
        ';CARTRIDGE_USED_STATE: [T]',
        '',
        f';ESTIMATION_FILAMENT_CARTRIDGE_0: [{filament_mm}]',
        f';MASS_CARTRIDGE_0: [{filament_g:.1f}]',
        f';MATERIAL_CARTRIDGE_0: [{material}]',
        f';ESTIMATION_FILAMENT: [{filament_mm}]',
        f';MASS: [{filament_g:.1f}]',
        f';MATERIAL: [{material}]',
        '',
        f';TOTAL_LAYER: [{total_layers}]',
        ';TOTAL_RAFTLAYER: [0]',
        f';TOTAL_MASS: [{filament_g:.1f}]',
    ]
    return lines


def generate_start_gcode(config, z_offset):
    """Generate 3DWOX start G-code sequence."""
    nozzle_temp = extract_config_value(config, 'nozzle_temperature', '200')
    bed_temp = extract_config_value(config, 'hot_plate_temp', '60')

    lines = [
        'T0\t;First Cartridge No: [0]',
        '',
        f'M140 S{bed_temp}\t\t;Heat up the bed without waiting',
        f'M104 T0 S{nozzle_temp}\t\t;Heat up the 0th nozzle without waiting',
        '',
        'M107\t;fan off',
        'G200\t;nozzle cleaning',
        'G21\t;metric values',
        'G90\t;absolute positioning',
        'G92 E-20\t;zero the extruded length',
        '',
        '',
        f'M190 S{bed_temp}\t\t;Heat up the bed',
        f'M109 T0 S{nozzle_temp}\t\t;Heat up 0th nozzle nozzle',
        '',
        'G28\t    ;Home',
        'M298\t;Move Nozzles on Bed plate',
        'G0 F9000 Z3.00\t;Z-leveling',
        f'M206 X0.0 Y0.0 Z{z_offset:.2f}\t\t;Offset z direction',
        '',
        'G1 F1800 E-6.000000\t\t;Prime nozzle (extrude 14mm)',
        'G1 F1800 E0.000000\t\t;Prime complete (extrude 6mm)',
        'G92 E0\t;Reset E position for print start',
    ]
    return lines


def normalize_coordinates(line):
    """Normalize shorthand decimals like Z.6 to Z0.6 for firmware compatibility."""
    return re.sub(r'([XYZEF])\.(\d)', r'\g<1>0.\2', line)


def convert_body(body_lines):
    """Convert body G-code: relative E to absolute, layer markers, filtering."""
    output = []
    cumulative_e = 0.0
    layer_num = 0
    commands_to_remove = {'M73', 'M201', 'M203', 'M204', 'M205', 'M83'}

    i = 0
    while i < len(body_lines):
        line = body_lines[i]
        stripped = line.strip()

        # Layer change conversion
        if stripped == ';LAYER_CHANGE':
            output.append(f';---------------------------------------------')
            output.append(f';LAYER:{layer_num}')
            output.append(f'M532 L{layer_num + 1}')
            layer_num += 1
            i += 1
            # Skip the ;Z: and ;HEIGHT: lines that follow
            while i < len(body_lines) and body_lines[i].strip().startswith((';Z:', ';HEIGHT:')):
                i += 1
            continue

        # Skip empty lines
        if not stripped:
            i += 1
            continue

        # Skip comments-only lines (Orca metadata)
        if stripped.startswith(';'):
            # Keep TYPE comments (useful for debugging)
            if stripped.startswith(';TYPE:') or stripped.startswith(';LAYER'):
                output.append(line)
            # Skip other Orca-specific comments
            i += 1
            continue

        # Check for commands to remove
        cmd = stripped.split()[0] if stripped else ''
        if cmd in commands_to_remove:
            i += 1
            continue

        # Handle G92 E0 (relative E reset) - absorb it
        if re.match(r'^G92\s+E0(\.0*)?\s*$', stripped):
            i += 1
            continue

        # Handle M106 - add T0
        if cmd == 'M106':
            m = re.search(r'S(\d+)', stripped)
            if m:
                speed = m.group(1)
                output.append(f'M106 T0 S{speed}')
            else:
                output.append('M106 T0')
            i += 1
            continue

        # Handle M107 - add T0
        if cmd == 'M107':
            output.append('M107 T0')
            i += 1
            continue

        # Convert E values in G0/G1 commands
        if cmd in ('G0', 'G1'):
            e_match = re.search(r'E(-?[\d.]+)', stripped)
            if e_match:
                relative_e = float(e_match.group(1))
                cumulative_e += relative_e
                # Replace E value with absolute
                new_line = re.sub(r'E-?[\d.]+', f'E{cumulative_e:.5f}', stripped)
                output.append(normalize_coordinates(new_line))
            else:
                output.append(normalize_coordinates(stripped))
            i += 1
            continue

        # Pass through other commands
        output.append(stripped)
        i += 1

    return output


def write_output(filepath, header, thumbnail, metadata, start_gcode, body, ):
    """Assemble and write the final 3DWOX G-code file."""
    with open(filepath, 'w', encoding='utf-8', newline='\n') as f:
        # Header
        for line in header:
            f.write(line + '\n')
        f.write('\n')

        # Thumbnail
        for line in thumbnail:
            f.write(line + '\n')
        f.write('\n')

        # Metadata
        for line in metadata:
            f.write(line + '\n')
        f.write('\n')

        # Start G-code
        for line in start_gcode:
            f.write(line + '\n')
        f.write('\n')

        # Body
        for line in body:
            f.write(line + '\n')
        f.write('\n')

        # End
        f.write('\n')
        f.write('M2\t;g-code end code for 3DWOX\n')
        f.write('\n')


def convert(input_path, output_path=None, printer_model=PRINTER_MODEL, z_offset=Z_OFFSET, verbose=True):
    """Run the full conversion pipeline.

    Args:
        input_path: Path to Orca Slicer .gcode file
        output_path: Output path. If None, overwrites input_path (post-processing mode).
        printer_model: Printer model string for metadata
        z_offset: Z-offset in mm
        verbose: Print progress to stdout
    """
    if output_path is None:
        output_path = input_path

    if verbose:
        print(f"Parsing: {input_path}")
    sections = parse_orca_gcode(input_path)

    config = sections['config']
    stats = sections['stats']
    body_lines = sections['body_lines']

    if verbose:
        print(f"  Layers: {sections['total_layers']} | Config: {len(config)} entries | Body: {len(body_lines)} lines")

    dimensions = calculate_dimensions(body_lines)
    header = generate_header(config, stats)

    thumbnail = convert_thumbnail(sections['thumbnail_300']) if sections['thumbnail_300'] else []
    metadata = generate_metadata(config, stats, dimensions, input_path, printer_model)
    start_gcode = generate_start_gcode(config, z_offset)
    converted_body = convert_body(body_lines)

    write_output(output_path, header, thumbnail, metadata, start_gcode, converted_body)

    if verbose:
        file_size = os.path.getsize(output_path)
        print(f"Done! {output_path} ({file_size / 1024:.0f} KB)")
        print(f"  {dimensions['x']:.1f} x {dimensions['y']:.1f} x {dimensions['z']:.1f} mm")
        print(f"  {stats.get('estimated_time', '?')} | {stats.get('filament_mm', 0):.0f}mm filament")


def main():
    """Entry point: detect post-processing mode vs CLI mode."""
    if len(sys.argv) == 2 and not sys.argv[1].startswith('-'):
        # Post-processing mode: Orca passes file path as only argument
        input_path = sys.argv[1]
        if not os.path.isfile(input_path):
            sys.exit(f"Error: '{input_path}' not found.")
        convert(input_path, output_path=None, verbose=False)
    else:
        # CLI mode with argparse
        parser = argparse.ArgumentParser(
            description='Convert Orca Slicer G-code to Sindoh 3DWOX format'
        )
        parser.add_argument('input', help='Input Orca Slicer .gcode file')
        parser.add_argument('-o', '--output', help='Output path (default: overwrites input)')
        parser.add_argument('--printer-model', default=PRINTER_MODEL, help=f'Printer model (default: {PRINTER_MODEL})')
        parser.add_argument('--z-offset', type=float, default=Z_OFFSET, help=f'Z-offset in mm (default: {Z_OFFSET})')
        parser.add_argument('-v', '--verbose', action='store_true', default=True, help='Print progress')
        args = parser.parse_args()

        if not os.path.isfile(args.input):
            sys.exit(f"Error: '{args.input}' not found.")

        convert(args.input, output_path=args.output, printer_model=args.printer_model,
                z_offset=args.z_offset, verbose=args.verbose)


if __name__ == '__main__':
    main()
