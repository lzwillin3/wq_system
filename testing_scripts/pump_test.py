from time import sleep

from gpiozero import PWMOutputDevice

# Hardware PWM pins wired to M1DCB2430RPE (A+ = GPIO 18 pin 12, B+ = GPIO 13 pin 33)
fwd_pwm = PWMOutputDevice(18, frequency=3000)
rev_pwm = PWMOutputDevice(13, frequency=3000)

# --- CALIBRATION CONSTANTS (BZ1203/ZL Single Head, #82 Tubing, 25 ft Run / 8 ft Lift) ---
MAX_FLOW_LPM = (
    8.2  # Derated for 8 ft lift + 25 ft friction loss (verify via bucket test)
)
MIN_DUTY = 0.32  # Minimum PWM to prevent stall under 8 ft static head + #82 pinch
DEADBAND_OFFSET = 0.08  # Compensates for motor load under suction head

# Line geometry constants (adjust if using 3/4" PEX: ~1.74 L)
LINE_VOLUME_L = 0.87  # 25 ft of 1/2" PEX holds ~0.87 Liters
PRIME_SECONDS = (
    14  # Time at 90% speed to pull water 25 ft horizontally & 8 ft vertically
)
PURGE_SECONDS = 7  # Time in reverse at 65% speed to clear all 25 ft + gravity drain

current_duty = 0.0


def set_raw_duty(duty):
    global current_duty
    duty = max(-1.0, min(1.0, duty))
    if duty > 0.01:
        rev_pwm.value = 0
        fwd_pwm.value = duty
    elif duty < -0.01:
        fwd_pwm.value = 0
        rev_pwm.value = abs(duty)
    else:
        fwd_pwm.value = 0
        rev_pwm.value = 0
    current_duty = duty


def ramp_duty(target_duty, ramp_time=1.2, steps=30):
    """Smoothly ramps PWM duty cycle to protect M1DCB2430RPE from inrush spikes."""
    target_duty = max(-1.0, min(1.0, target_duty))

    if (current_duty > 0 and target_duty < 0) or (current_duty < 0 and target_duty > 0):
        ramp_duty(0.0, ramp_time=0.5, steps=15)
        sleep(0.3)

    step_delay = ramp_time / steps
    start_duty = current_duty
    for i in range(1, steps + 1):
        set_raw_duty(start_duty + (target_duty - start_duty) * (i / steps))
        sleep(step_delay)


def lpm_to_duty(flow_lpm):
    if flow_lpm <= 0:
        return 0.0
    clamped_flow = min(flow_lpm, MAX_FLOW_LPM)
    duty = (clamped_flow / MAX_FLOW_LPM) + DEADBAND_OFFSET
    return max(MIN_DUTY, min(1.0, duty))


def run_at_flow(flow_lpm, reverse=False, ramp_time=1.0):
    if flow_lpm <= 0:
        ramp_duty(0.0, ramp_time=ramp_time)
        return
    duty = lpm_to_duty(flow_lpm)
    ramp_duty(-duty if reverse else duty, ramp_time=ramp_time)


def prime_and_dispense(liters, flow_lpm=5.5, purge_after=True):
    """
    1. Primes the 25 ft / 8 ft intake line at 90% speed.
    2. Dispenses the requested sample volume at target L/min.
    3. Optionally reverse-purges the entire 25 ft line back to the source.
    """
    print(f"Priming 25 ft line (8 ft lift) at 90% speed for {PRIME_SECONDS}s...")
    ramp_duty(0.90, ramp_time=1.2)
    sleep(PRIME_SECONDS)

    flow_lpm = max(MIN_DUTY * MAX_FLOW_LPM, min(flow_lpm, MAX_FLOW_LPM))
    run_time_sec = (liters / flow_lpm) * 60.0

    print(
        f"Dispensing {liters:.2f} L at {flow_lpm:.1f} L/min (~{run_time_sec:.1f}s)..."
    )
    run_at_flow(flow_lpm, reverse=False, ramp_time=0.8)
    sleep(max(0.0, run_time_sec - 0.8))
    ramp_duty(0.0, ramp_time=0.6)

    if purge_after:
        sleep(1.0)
        print(f"Reverse purging 25 ft line at 65% speed for {PURGE_SECONDS}s...")
        ramp_duty(-0.65, ramp_time=0.8)
        sleep(PURGE_SECONDS)
        ramp_duty(0.0, ramp_time=0.6)


try:
    # Run a full cycle: prime 25 ft line, pump 5.0 L, then reverse-purge the line
    prime_and_dispense(liters=5.0, flow_lpm=5.5, purge_after=True)

finally:
    set_raw_duty(0.0)
    fwd_pwm.close()
    rev_pwm.close()
