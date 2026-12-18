with Ada.Real_Time; use Ada.Real_Time;
with Pico2_Tasks;

procedure Pico2_Blink is
begin
   loop
      delay until Clock + Seconds (1);
   end loop;
end Pico2_Blink;
