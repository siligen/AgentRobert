# Skill: Headless GUI Verification

## Crisp Skill Definition
The **Headless GUI Verification Skill** is a specialized testing capability designed to validate the functional logic of Graphical User Interface (GUI) applications in environments lacking a physical monitor (e.g., CI/CD pipelines, Docker containers, or remote servers). It achieves this by combining an X11 virtual framebuffer with a sophisticated input interception proxy.

## Capabilities
- **Virtual Display Management**: Automatically initializes and tears down `Xvfb` using `pyvirtualdisplay` to prevent application crashes in headless modes.
- **Interaction Interception**: Monkey-patches popular automation libraries (`PyAutoGUI`, `Selenium`) to capture user inputs (clicks, keystrokes, movements) without requiring physical hardware.
- **Interaction Tracing**: Generates a `session_trace.json` containing a timestamped log of every intercepted event.
- **Automated Assertion**: Provides utilities to compare runtime interaction traces against "Golden Master" interaction logs to detect UI regressions.
- **Visual Snapshotting**: Captures screenshots from the virtual framebuffer to allow for visual debugging of the headless state.

## Instructions for Use

### 1. Prerequisites
Ensure `xvfb` is installed on your system:
```bash
sudo apt-get install xvfb
```

### 2. Basic Implementation Pattern
Wrap your existing GUI test logic within the `HeadlessGUIContext` manager.

```python
from skills.headless_gui_verification.core import HeadlessGUIContext
import pyautogui

def test_button_click_logic():
    with HeadlessGUIContext() as context:
        # 1. Launch your GUI application here
        # 2. Perform interactions using standard libraries
        pyautogui.click(100, 150) 
        pyautogui.write("Hello QA")
        
        # 3. The skill automatically intercepts these and logs them
        
        # 4. Assertions
        trace = context.get_trace()
        assert any(event['type'] == 'click' and event['coords'] == (100, 150) for event in trace)

if __name__ == "__main__":
    test_button_click_logic()
```

### 3. Verifying against Golden Traces
Use the `verify_trace_integrity` utility to compare a new session against a known good trace.

```python
from skills.headless_gui_verification.utils import verify_trace_integrity

def test_regression():
    with HeadlessGUIContext() as context:
        # Run application steps...
        pass
    
    # Compare current trace with the master reference
    result = verify_trace_integrity(
        current_trace="path/to/new_trace.json",
        golden_trace="path/to/golden_master.json"
    )
    assert result.is_match is True
```

## Usage Examples

### Scenario: Testing a Tkinter Login Screen in GitHub Actions
**Problem**: The test fails because `display: :0` is not found.
**Solution**:
1. Use the `HeadlessGUIContext`.
2. The skill creates a `:99` display internally.
3. `PyAutoGUI` calls are intercepted.
4. The CI runner captures the `session_trace.json` as an artifact for review.

## Error Handling
- **Xvfb Failure**: If `Xvfb` cannot start, the skill will automatically switch to `Pure Mocking Mode`. In this mode, no virtual display is created, but inputs are still intercepted and logged (though visual-dependent tests like screenshots will fail).
- **Permission Errors**: Ensure the user running the test has permissions to access `/tmp/.X11-unix`.
