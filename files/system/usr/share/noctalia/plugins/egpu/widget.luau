local busy = false

local function refresh()
  if busy then
    return
  end
  busy = noctalia.runAsync("switcherooctl list", function(result)
    busy = false
    local present = result.exitCode == 0 and string.find(result.stdout, "Discrete:%s*yes") ~= nil
    barWidget.setVisible(present)
  end)
end

barWidget.setText("eGPU")
barWidget.setGlyph("cpu")
barWidget.setTooltip("eGPU connected")
barWidget.setVisible(false)
noctalia.setUpdateInterval(5000)
refresh()

function update()
  refresh()
end

function onClick()
  noctalia.runAsync("notify-send 'GPUs' \"$(switcherooctl list)\"")
end
