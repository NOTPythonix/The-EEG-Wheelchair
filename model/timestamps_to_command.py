# timestamps is a list, where each event is milliseconds since start of window
def timestamps_to_command(timestamps, commands_map, command_length, command_gap):
    # make sub functions?
    # Step 1: Split into commands (using command_gap)
    # Step 2: Grab the latest command
    # Step 3: Count number of dots
    # Step 3a: If not enough, treat as stop and skip
    # Step 3b: If too long, treat as stop and skip (already identified as command on the previous call of this function, now immediate stop needed)
    # Step 4: See gap between each dot
    # Step 5: Identify the short vs long gap (if there)
    # Step 6: Convert to dot form
    # Step 7: Identify the command (using commands_map)