with Ada.Real_Time; use Ada.Real_Time;
with Interfaces; use Interfaces;
with System;
with System.Storage_Elements; use System.Storage_Elements;

package body Pico2_Tasks is
   --  RP2350 GPIO25, the Pico 2 onboard LED. Addresses are from the RP2350
   --  datasheet: IO_BANK0, PADS_BANK0, and SIO.
   Led_Mask : constant Unsigned_32 := 2 ** 25;

   procedure Write32 (Addr : System.Address; Value : Unsigned_32) is
      Word : Unsigned_32 with Address => Addr, Import, Volatile;
   begin
      Word := Value;
   end Write32;

   task body Blink is
      Next : Time := Clock;
   begin
      Write32 (To_Address (16#4002_80CC#), 5);        -- GPIO25 FUNCSEL = SIO
      Write32 (To_Address (16#4003_B068#), 16#180#);  -- clear pad ISO and OD
      Write32 (To_Address (16#D000_0038#), Led_Mask); -- output enable
      loop
         Write32 (To_Address (16#D000_0018#), Led_Mask); -- drive high
         Next := Next + Milliseconds (250);
         delay until Next;
         Write32 (To_Address (16#D000_0020#), Led_Mask); -- drive low
         Next := Next + Milliseconds (250);
         delay until Next;
      end loop;
   end Blink;

   task body Core1 is
      Next : Time := Clock;
   begin
      loop
         Next := Next + Seconds (1);
         delay until Next;
      end loop;
   end Core1;
end Pico2_Tasks;
