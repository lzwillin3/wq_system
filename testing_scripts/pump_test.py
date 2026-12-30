from time import sleep

from gpiozero import PWMOutputDevice

# Hardware PWM pins wired to M1DCB2430RPE (A+ = GPIO 18 [Pin 12], B+ = GPIO 13 [Pin 33])
fwd_pwm = PWMOutputDevice(18, frequency=3000)
rev_pwm = PWMOutputDevice(13, frequency=3000)

# --- CALIBRATION CONSTANTS (BZ1203/ZL Single Head, #82 Tubing, 25 ft Run / 8 ft Lift) ---
MAX_FLOW_GPM = 2.00  # Calibrated: 4.0 gallons in 2.0 minutes (~7.57 L/min)
MIN_DUTY = 0.32  # Minimum PWM to prevent stall under 8 ft static head + #82 pinch
DEADBAND_OFFSET = 0.08  # Compensates for motor load under suction head

# Line geometry & cycle constants (adjust if using 3/4" PEX: ~0.46 gal)
LINE_VOLUME_GAL = 0.23  # 25 ft of 1/2" PEX holds ~0.23 gallons
PRIME_SECONDS = (
    9  # Time at 90% speed to pull water 25 ft horizontally & 8 ft vertically
)
PURGE_DUTY = 0.65  # Reverse purge PWM duty cycle (65% avoids low-duty motor whine)
PURGE_SECONDS = 9  # Time in reverse at PURGE_DUTY to clear all 25 ft + gravity drain

# Stopping behavior: False = coast (0, 0), True = active brake (1, 1) after dispense
USE_ACTIVE_BRAKE = False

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


def brake_stop(hold_time=0.4):
    """Engages M1DCB2430RPE active brake (A+=1, B+=1), then returns to coast (0, 0)."""
    global current_duty
    fwd_pwm.value = 1.0
    rev_pwm.value = 1.0
    sleep(hold_time)
    fwd_pwm.value = 0.0
    rev_pwm.value = 0.0
    current_duty = 0.0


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


def gpm_to_duty(flow_gpm):
    if flow_gpm <= 0:
        return 0.0
    clamped_flow = min(flow_gpm, MAX_FLOW_GPM)
    duty = (clamped_flow / MAX_FLOW_GPM) + DEADBAND_OFFSET
    return max(MIN_DUTY, min(1.0, duty))


def run_at_flow(flow_gpm, reverse=False, ramp_time=1.0):
    if flow_gpm <= 0:
        ramp_duty(0.0, ramp_time=ramp_time)
        return
    duty = gpm_to_duty(flow_gpm)
    ramp_duty(-duty if reverse else duty, ramp_time=ramp_time)


def prime_and_dispense(
    gallons, flow_gpm=MAX_FLOW_GPM, purge_after=True, active_brake=USE_ACTIVE_BRAKE
):
    """
    1. Primes the 25 ft / 8 ft intake line at 90% speed.
    2. Dispenses the requested volume in gallons at target GPM (defaults to max flow).
    3. Optionally reverse-purges the entire 25 ft line back to the source.
    """
    print(f"Priming 25 ft line (8 ft lift) at 90% speed for {PRIME_SECONDS}s...")
    ramp_duty(0.90, ramp_time=1.2)
    sleep(PRIME_SECONDS)

    flow_gpm = max(MIN_DUTY * MAX_FLOW_GPM, min(flow_gpm, MAX_FLOW_GPM))
    run_time_sec = (gallons / flow_gpm) * 60.0
    print(
        f"Dispensing {gallons:.2f} gal at {flow_gpm:.2f} GPM (~{run_time_sec:.1f}s)..."
    )
    run_at_flow(flow_gpm, reverse=False, ramp_time=0.8)
    sleep(max(0.0, run_time_sec - 0.8))
    ramp_duty(0.0, ramp_time=0.6)

    if active_brake:
        brake_stop(hold_time=0.4)

    if purge_after:
        sleep(1.0)
        print(
            f"Reverse purging 25 ft line at {int(PURGE_DUTY * 100)}% speed for {PURGE_SECONDS}s..."
        )
        ramp_duty(-PURGE_DUTY, ramp_time=0.8)
        sleep(PURGE_SECONDS)
        ramp_duty(0.0, ramp_time=0.6)


try:
    # Run a full cycle: prime 25 ft line, pump 2.0 gallons at max flow, then reverse-purge
    prime_and_dispense(gallons=2.0, flow_gpm=MAX_FLOW_GPM, purge_after=True)
finally:
    set_raw_duty(0.0)
    fwd_pwm.close()
    rev_pwm.close()
