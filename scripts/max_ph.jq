reduce .features[]?.properties.ph_0_5_cm as $value (null;
  if ($value | type) == "number" then
    if . == null or $value > . then $value else . end
  else . end
) | select(. != null)
