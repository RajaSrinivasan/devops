package Pico2_Tasks is
   --  Library-level tasks. The Jorvik profile rejects tasks declared inside
   --  a subprogram (No_Task_Hierarchy).
   task Blink;
   task Core1 with CPU => 2;
end Pico2_Tasks;
