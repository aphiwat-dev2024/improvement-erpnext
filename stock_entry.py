import frappe
from frappe import _
from frappe.utils import cint
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry


class CustomStockEntry(StockEntry):
    def on_submit(self):
        # ค่าเริ่มต้น: ไม่ต้องสร้าง SRE ใหม่
        self.flags.create_sre_after_submit = False

        # 1) ยกเลิกการจองก่อน (จะ set ธงให้เองถ้ายกเลิกได้จริง)
        self.cancel_stock_reservation()

        # 2) รันลอจิกเดิมทั้งหมดของ StockEntry
        super().on_submit()

        # 3) ถ้ายกเลิกได้จริง ค่อยสร้างการจองใหม่ (รันท้ายสุด)
        if self.flags.get("create_sre_after_submit"):
            self.create_new_stock_reservation()

    def cancel_stock_reservation(self):
        se = self

        # กันกรณีไม่มี items
        if not getattr(se, "items", None) or not se.items:
            return

        # เก็บรายการ item ที่ยกเลิก SRE สำเร็จ
        cancelled_items = []
        # เก็บข้อมูล SRE ที่ถูกยกเลิกไว้สำหรับ clone
        cancelled_sre_dict = {}

        # Loop ผ่าน item ทั้งหมด
        for item_row in se.items:
            material_request = item_row.get("material_request")
            reference_purchase_receipt = item_row.get("reference_purchase_receipt")
            stock_reservation_entry = None
            reserved_row_data = None

            # กรณีที่ 1: จาก Material Request (โค้ดเดิม)
            if material_request:
                try:
                    mr_doc = frappe.get_doc("Material Request", material_request)
                except frappe.DoesNotExistError:
                    continue  # ไม่มี MR ก็ไปตัวต่อไป

                # หาแถวตรงเงื่อนไข (รองรับทั้งที่มีและไม่มี Serial Number)
                found_match = False
                for row in getattr(mr_doc, "custom_reserved_serial_numbers", []):
                    if (
                        row.parent == material_request
                        and row.item_code == item_row.item_code
                        and cint(row.get("get_reserved_serial", 0)) == 1  # ตรวจสอบ get_reserved_serial = 1
                    ):
                        stock_reservation_entry = row.reservation_ref
                        reserved_row_data = row  # เก็บข้อมูลแถวไว้ใช้ตอนสร้างใหม่
                        found_match = True
                        break

                if not found_match:
                    continue  # ไม่เข้าเงื่อนไข -> ไปตัวต่อไป

            # กรณีที่ 2: Material Transfer กับ reference_purchase_receipt (ใหม่)
            elif se.stock_entry_type == "Material Transfer" and reference_purchase_receipt:
                # หา Stock Reservation Entry ที่มี from_voucher_no = reference_purchase_receipt
                sre_list = frappe.get_all(
                    "Stock Reservation Entry",
                    filters={
                        "from_voucher_no": reference_purchase_receipt,
                        "item_code": item_row.item_code,
                        "docstatus": 1,
                        "status": "Reserved"
                    },
                    limit_page_length=1
                )
                
                if sre_list:
                    stock_reservation_entry = sre_list[0].name
                    # สร้าง reserved_row_data จากข้อมูล item_row
                    reserved_row_data = frappe._dict({
                        "item_code": item_row.item_code,
                        "qty": item_row.qty,
                        "serial_no": item_row.get("serial_no"),
                        "batch_no": item_row.get("batch_no")
                    })
                else:
                    continue  # ไม่เจอ SRE ก็ไปตัวต่อไป

            # ถ้ายังไม่เจอจาก MR และ Material Transfer ใช้จาก field ใน item (โค้ดเดิม)
            if not stock_reservation_entry:
                stock_reservation_entry = item_row.get("stock_reservation_entry")

            if not stock_reservation_entry:
                continue

            try:
                sre = frappe.get_doc("Stock Reservation Entry", stock_reservation_entry)
            except frappe.DoesNotExistError:
                continue

            # ยกเลิกเฉพาะสถานะ Reserved เท่านั้น
            if sre.status != "Reserved":
                continue

            # เก็บข้อมูล SRE เดิมไว้สำหรับ clone ก่อนยกเลิก
            sre_copy = frappe.copy_doc(sre)
            cancelled_sre_dict[sre.name] = sre_copy

            # ผ่อนปรน validation ตอนยกเลิก
            sre.flags.ignore_links = True
            sre.flags.ignore_validate_update_after_submit = True

            # ยกเลิกสำเร็จ -> เก็บไว้ในรายการที่จะต้องสร้างใหม่
            if sre.docstatus == 1:
                sre.cancel()
                # เก็บทั้ง item_row และ reserved_row_data และ cancelled_sre_name
                item_row.reserved_row_data = reserved_row_data
                item_row.cancelled_sre_name = sre.name
                cancelled_items.append(item_row)

        # ถ้ามี item ที่ยกเลิก SRE สำเร็จ -> ตั้งธงให้ไปสร้างใหม่หลัง super().on_submit()
        if cancelled_items:
            self.flags.create_sre_after_submit = True
            self.flags.cancelled_items = cancelled_items
            self.flags.cancelled_sre_dict = cancelled_sre_dict

    def create_new_stock_reservation(self):
        se = self

        # ใช้รายการ item ที่ยกเลิก SRE สำเร็จ
        cancelled_items = self.flags.get("cancelled_items", [])
        
        if not cancelled_items:
            return

        # เก็บรายการ SRE ที่ถูกยกเลิกไว้สำหรับ clone
        cancelled_sre_dict = getattr(self.flags, 'cancelled_sre_dict', {})

        # Loop ผ่าน item ที่ยกเลิกสำเร็จ
        for item_row in cancelled_items:
            new_warehouse = item_row.get("t_warehouse")
            if not new_warehouse:
                frappe.throw(_("Target warehouse (t_warehouse) not found in Stock Entry item for item: {}").format(item_row.item_code))

            item_code_to_copy = item_row.item_code
            reserved_row_data = getattr(item_row, 'reserved_row_data', None)

            # หา SRE ที่ถูกยกเลิกไปสำหรับ clone (ใช้ข้อมูลจาก flags)
            cancelled_sre_name = getattr(item_row, 'cancelled_sre_name', None)
            if cancelled_sre_name and cancelled_sre_name in cancelled_sre_dict:
                src = cancelled_sre_dict[cancelled_sre_name]
            else:
                # หา SRE แม่แบบจาก item_code (fallback)
                sr_list = frappe.get_all(
                    "Stock Reservation Entry",
                    filters={"item_code": item_code_to_copy},
                    limit_page_length=1
                )
                if not sr_list:
                    continue  # ไม่พบก็ไปตัวต่อไป
                src = frappe.get_doc("Stock Reservation Entry", sr_list[0].name)

            # กันการสร้างซ้ำ
            existing = frappe.get_all(
                "Stock Reservation Entry",
                filters={
                    "item_code": src.item_code,
                    "warehouse": new_warehouse,
                    "voucher_type": src.voucher_type,
                    "voucher_no": src.voucher_no,
                    "voucher_detail_no": src.voucher_detail_no,
                    "docstatus": 1,
                    "status": ["in", ["Reserved", "Partially Reserved", "Open"]],
                },
                limit_page_length=1,
            )
            if existing:
                continue  # มีอยู่แล้วก็ไปตัวต่อไป

            # Clone SRE เดิมโดยเปลี่ยนแค่ warehouse
            new_sre = frappe.copy_doc(src)
            new_sre.name = None  # ให้ frappe สร้าง name ใหม่
            new_sre.warehouse = new_warehouse
            new_sre.status = "Reserved"
            
            # ปรับปรุง sb_entries ให้ใช้ warehouse ใหม่
            if new_sre.sb_entries:
                for sb_entry in new_sre.sb_entries:
                    sb_entry.warehouse = new_warehouse
                    sb_entry.name = None  # ให้ frappe สร้าง name ใหม่
                    sb_entry.parent = None  # จะถูก set เมื่อ insert

            # สำหรับกรณี Material Transfer ให้คัดลอก from_voucher_no ด้วย (ถ้าไม่มีอยู่แล้ว)
            if se.stock_entry_type == "Material Transfer" and item_row.get("reference_purchase_receipt"):
                if not new_sre.from_voucher_no:
                    new_sre.from_voucher_no = item_row.get("reference_purchase_receipt")

            try:
                new_sre.insert()
                new_sre.submit()
                frappe.logger().info(f"Successfully created new SRE for item {item_row.item_code} at warehouse {new_warehouse}")
            except Exception as e:
                frappe.log_error(f"Error creating new SRE for item {item_row.item_code}: {str(e)}")
                continue
