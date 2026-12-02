# 後台重製訂單正式部署

- 備份 PostgreSQL 與私有圖檔，記下 Railway 目前健康的部署 ID。先執行 `20261202090000_remanufacture_orders.sql`，再部署程式。Migration 會新增重製來源欄位、索引、保留歷史的保護與一個原子建單函式。
- 先維持 `ORDER_REMAKE_ENABLED=false`，確認一般結帳、自動派送、後台訂單和 R2 私有圖可讀。店主核准開放後再設定 `ORDER_REMAKE_ENABLED=true`。銳印仍受既有 `ORDER_PIXEL_REPRINT_ENABLED` 安全開關及設備設定控制。
- 一筆 `MK-` 訂單會保存來源版本、專屬列印任務與原商品資訊。建單、版本和待送任務一起提交。營運報表排除重製單，沒有收款、銷售帳或庫存交易。複查不明結果時只查瑞印原任務。
- 存有原刀圖時，編輯器依原始印刷框對位。只有合成圖且缺少封存刀圖的舊單仍可見原圖；畫面提示缺少刀圖。送印仍依歷史任務的生產圖雜湊、720 DPI、尺寸、定位及透明限制驗證。
- 需要停用新建重製單時，優先關閉 `ORDER_REMAKE_ENABLED`。若需同時停用歷史修改版送印，關閉 `ORDER_PIXEL_REPRINT_ENABLED`。保留 Migration、R2 圖檔和派送紀錄。一旦開始建立重製單，回退版本須保留報表排除及歷史保護。
