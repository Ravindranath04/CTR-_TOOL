CTR AUTO-CAD WEB APP — INPUT TEMPLATES AND WORKFLOW
====================================================

FILES
-----
1. CTR_AutoCAD_Generator_Fitted.py
2. ctr_circuit_layout.py
3. CTR_Relay_Input_Template.xlsx
4. Relay_Rack_Circuit_Input_Template.xlsx
5. requirements_ctr_web.txt

INSTALL AND RUN (Windows)
-------------------------
1. Extract the ZIP to a normal writable folder (do not run from inside the ZIP).
2. Open PowerShell in that folder.
3. Install dependencies:
      py -m pip install -r requirements_ctr_web.txt
4. Start the web application:
      py CTR_AutoCAD_Generator_Fitted.py
5. Open:
      http://127.0.0.1:5000
6. Select CTR Rows or Relay-rack circuit layout.
7. Download the matching Excel template from the page, fill it, and upload it with your
   organisation's DXF title-block template.
8. Generate the drawing and open the returned DXF in AutoCAD.

CTR RELAY WORKBOOK
------------------
Worksheet: CTR_Pin_Schedule
Required identifiers:
- CTR_Row: strip/row name (A, B, C, ...)
- Pin_No: positive whole-number pin number; each (CTR_Row, Pin_No) must be unique.

Label columns, in order:
- Top_Signal_Label: signal text above the terminal.
- Top_Text_Orientation: HORIZONTAL or VERTICAL.
- Upper_Top_Cable_Label: upper cable/bracket label.
- Bottom_Cable_Label: existing lower cable/bracket label.
- Bottom_Circle_Tag: optional continuation tag shown in a circle at the end of a
  bottom cable bracket.
- Bottom_Signal_Label: signal text below the terminal.
- Bottom_Text_Orientation: HORIZONTAL or VERTICAL.
- Lower_Bottom_Cable_Label: additional cable/bracket label below Bottom_Cable_Label.

Grouping rules:
- Same non-empty label values are grouped only across consecutive pin numbers in the
  same CTR_Row.
- Top/bottom signal grouping also requires matching text orientation.
- A blank label, changed label, changed orientation, or missing pin number ends a group.
- Grouped bottom signal labels use a shared connector under the associated pin span.
- Long horizontal labels are fitted/wrapped within the assigned pin span.
- Do not rename the worksheet or headers. The Excel file includes a READ_ME_FIRST
  sheet with per-column descriptions and examples.

RELAY-RACK CIRCUIT WORKBOOK
---------------------------
Worksheets and columns:
- Rack_Header: Parameter, Value. Set Rack_Title.
- Power_Groups: Group_ID, Pin_Count, Gap_Before_Pitches, Draw_N_Row, Pin_Tags,
  Pin_Labels, B_Bus_Line, B_Label, N_Bus_Line, N_Label.
  Power groups are placed left-to-right. Pin_Tags and Pin_Labels are comma-separated
  left-to-right values. Draw_N_Row controls the N24V tube row. B/N bus flags accept
  YES or NO.
- Relay_Strip: Relay_No, Line_1, Line_2, Line_3, Line_4, Is_Spare.
  Each row creates one relay cell, in row order. Up to four caption lines are supported.
  Use | inside a caption to force another line. Is_Spare accepts YES or NO.
- Rack_Blocks: Block_ID, Block_Type, X_Start_Cell, Width_Cells, Y_Offset_Cells,
  Height_Cells, Text_Inside, Caption_Above, Caption_Below, Bold_Caption.
  Block_Type must be BOX, POWER_PAIR or SWITCH_3POS. Coordinates are in relay-cell
  units. X_Start_Cell is measured from the relay strip's left edge. Y_Offset_Cells is
  the positive distance down from the relay strip. Blocks that overlap one another
  are rejected with a clear error. Captions can use | for line breaks.
- Circuit_Settings: Parameter, Value. Optional numeric geometry/text settings. The
  template includes defaults; change only when necessary.

IMPORTANT BEFORE PRODUCTION
---------------------------
- The sample rows in both templates are examples only. Replace them with approved
  project data before generating construction/production drawings.
- Always compare the generated DXF against the approved source schedule and engineering
  design. This tool automates drafting; it does not approve engineering correctness.
- The generated drawing is uniformly scaled to fit the available DXF template drawing
  area. If source text is unusually long or many labels are assigned to a very small
  pin span, review the result at normal plotting scale.
- Use the correct DXF title-block template supplied for your project.
