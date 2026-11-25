;+
; 第3题：三种监督分类 + 多数投票 + 不确定性评价
;
; 分类器与特征空间配对：
;   A 最小距离(MD)  -> 原始反射率：B,G,R,NIR（4维）
;   B 最大似然(ML)  -> PCA 前3主成分（3维）
;   C 光谱角(SAM)   -> NDVI, NDWI, SWIR（3维）
;
; 输出：
;   Result_MD.tif / Result_ML.tif / Result_SAM.tif
;   Mask_MD / Mask_ML / Mask_SAM
;   Final_Vote.tif / Reliability_Map.tif
;
; 解题思路：
;   1. 读取影像并打印元数据
;   2. 加载或交互创建三类训练样本 ROI（植被/水体/建筑）
;   3. 构建三种特征影像/波段组合后分别监督分类
;   4. 提取目标类别二值掩膜
;   5. 三掩膜求和：0/3->可靠性3；1/2->可靠性1；投票>=2->目标类
;-
PRO homework3_supervised_classification

  COMPILE_OPT IDL2

  ;---------- 用户参数 ----------
  input_file   = 'D:\data\scene.tif'
  output_dir   = 'D:\data\output\hw3\'
  roi_file     = 'D:\data\training.roi'   ; ENVI ROI 文件（含3类样本）

  ; 目标类别名称（须与 ROI 中类别名一致）
  target_class = '建筑'

  ; Landsat 8 波段（1-based）
  band_blue  = 2
  band_green = 3
  band_red   = 4
  band_nir   = 5
  band_swir  = 6

  class_names = ['植被', '水体', '建筑']

  IF ~FILE_TEST(output_dir, /DIRECTORY) THEN FILE_MKDIR, output_dir

  ;---------- 打开影像并查询 ----------
  ENVI_OPEN_FILE, input_file, R_FID=fid
  IF fid EQ -1 THEN BEGIN
    PRINT, '无法打开: ', input_file
    RETURN
  ENDIF

  ENVI_FILE_QUERY, fid, NS=ns, NL=nl, NB=nb, DATA_TYPE=dt, $
    MAP_INFO=map_info

  PRINT, '========== 影像基本信息 =========='
  PRINT, '行数     : ', nl
  PRINT, '列数     : ', ns
  PRINT, '波段数   : ', nb
  PRINT, '数据类型 : ', hw3_dtype_name(dt)
  IF map_info NE !NULL THEN BEGIN
    PRINT, '投影     : ', map_info.PROJECTION.NAME
    IF TAG_EXIST(map_info, 'UTM_ZONE') THEN $
      PRINT, 'UTM Zone : ', map_info.UTM_ZONE
  ENDIF
  PRINT, '=================================='

  dims = [-1, 0, ns - 1, 0, nl - 1]

  ;---------- 读取 ROI ----------
  IF ~FILE_TEST(roi_file) THEN BEGIN
    PRINT, '未找到 ROI 文件，请先在 ENVI 中勾绘三类样本并保存为: ', roi_file
    ENVI_FILE_MNG, id=fid, /REMOVE
    RETURN
  ENDIF

  ENVI_RESTORE_ROIS, roi_file, NUM_ROIS=n_roi, ROIS=rois
  roi_ids = LINDGEN(n_roi)

  ;---------- 特征空间 A：B,G,R,NIR ----------
  pos_md = [band_blue, band_green, band_red, band_nir] - 1
  r_md = hw3_classify(fid, dims, pos_md, roi_ids, rois, method=1, $
    out_file=output_dir + 'Result_MD.dat')

  ;---------- 特征空间 B：PCA 前3主成分 ----------
  pos_all = LINDGEN(nb)
  r_pc = hw3_pca_stack(fid, dims, pos_all, nb, ns, nl, map_info, $
    output_dir + 'PCA_stack.dat')
  pos_ml = [0, 1, 2]
  r_ml = hw3_classify(r_pc, dims, pos_ml, roi_ids, rois, method=3, $
    out_file=output_dir + 'Result_ML.dat')

  ;---------- 特征空间 C：NDVI, NDWI, SWIR ----------
  r_idx = hw3_index_stack(fid, dims, band_green, band_red, band_nir, band_swir, $
    ns, nl, map_info, output_dir + 'Index_stack.dat')
  pos_sam = [0, 1, 2]
  r_sam = hw3_classify(r_idx, dims, pos_sam, roi_ids, rois, method=4, $
    out_file=output_dir + 'Result_SAM.dat')

  ENVI_FILE_MNG, id=fid, /REMOVE

  ;---------- 读取三幅分类结果 ----------
  cls_md  = hw3_read_class(r_md,  ns, nl)
  cls_ml  = hw3_read_class(r_ml,  ns, nl)
  cls_sam = hw3_read_class(r_sam, ns, nl)

  ; 导出完整分类图（GeoTIFF）
  hw3_export_tiff, r_md,  output_dir + 'Result_MD.tif'
  hw3_export_tiff, r_ml,  output_dir + 'Result_ML.tif'
  hw3_export_tiff, r_sam, output_dir + 'Result_SAM.tif'

  ; 目标类别索引（1-based，与 class_names 顺序一致）
  target_idx = WHERE(class_names EQ target_class, cnt)
  IF cnt EQ 0 THEN BEGIN
    PRINT, '目标类别名无效: ', target_class
    RETURN
  ENDIF
  target_idx = target_idx[0] + 1

  mask_md  = BYTE(cls_md  EQ target_idx)
  mask_ml  = BYTE(cls_ml  EQ target_idx)
  mask_sam = BYTE(cls_sam EQ target_idx)

  ENVI_WRITE_ENVI_FILE, output_dir + 'Mask_MD.dat',  mask_md,  /BYTE
  ENVI_WRITE_ENVI_FILE, output_dir + 'Mask_ML.dat',  mask_ml,  /BYTE
  ENVI_WRITE_ENVI_FILE, output_dir + 'Mask_SAM.dat', mask_sam, /BYTE

  ;---------- 多数投票 ----------
  vote_sum = LONG(mask_md) + LONG(mask_ml) + LONG(mask_sam)
  final_vote = BYTE(vote_sum GE 2)

  ;---------- 不确定性图 ----------
  reliability = BYTARR(ns, nl)
  agree = (vote_sum EQ 0) OR (vote_sum EQ 3)
  disagree = (vote_sum EQ 1) OR (vote_sum EQ 2)
  reliability[WHERE(agree)]    = 3
  reliability[WHERE(disagree)] = 1

  ENVI_WRITE_ENVI_FILE, output_dir + 'Final_Vote.dat',      final_vote,  /BYTE
  ENVI_WRITE_ENVI_FILE, output_dir + 'Reliability_Map.dat', reliability, /BYTE

  hw3_export_tiff, output_dir + 'Final_Vote.dat',      output_dir + 'Final_Vote.tif'
  hw3_export_tiff, output_dir + 'Reliability_Map.dat', output_dir + 'Reliability_Map.tif'

  ;---------- 对比统计 ----------
  n_pix = LONG(ns) * LONG(nl)
  PRINT, ''
  PRINT, '========== 目标类别: ', target_class, ' =========='
  PRINT, 'MD  提取像元数: ', TOTAL(mask_md)
  PRINT, 'ML  提取像元数: ', TOTAL(mask_ml)
  PRINT, 'SAM 提取像元数: ', TOTAL(mask_sam)
  PRINT, '投票融合像元数: ', TOTAL(final_vote)
  PRINT, '高可靠像元(3): ', TOTAL(reliability EQ 3), ' (', $
    FLOAT(TOTAL(reliability EQ 3))/n_pix*100.0, ' %)'
  PRINT, '低可靠像元(1): ', TOTAL(reliability EQ 1), ' (', $
    FLOAT(TOTAL(reliability EQ 1))/n_pix*100.0, ' %)'
  PRINT, '结果目录: ', output_dir
  PRINT, '=========================================='

END

;---------- 监督分类 ----------
FUNCTION hw3_classify, fid, dims, pos, roi_ids, rois, method=method, out_file=out_file

  ENVI_DOIT, 'ClassDoIt', $
    FID=fid, DIMS=dims, POS=pos, $
    ROI_IDS=roi_ids, ROIS=rois, $
    CLASS_METHOD=method, $
    OUT_NAME=out_file, $
    R_FID=r_fid

  RETURN, r_fid
END

;---------- PCA 前三主成分堆叠 ----------
FUNCTION hw3_pca_stack, fid, dims, pos_all, nb, ns, nl, map_info, out_file

  ; RpcDoIt 输出全部主成分；分类时仅使用前 3 个（PC1~PC3）
  ENVI_DOIT, 'RpcDoIt', $
    FID=fid, DIMS=dims, POS=pos_all, $
    OUT_NAME=out_file, $
    R_FID=r_fid

  RETURN, r_fid
END

;---------- NDVI + NDWI + SWIR 特征堆叠 ----------
FUNCTION hw3_index_stack, fid, dims, bg, br, bn, bs, ns, nl, map_info, out_file

  green = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=bg - 1))
  red   = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=br - 1))
  nir   = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=bn - 1))
  swir  = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=bs - 1))

  ndvi = FLTARR(ns, nl)
  ndwi = FLTARR(ns, nl)
  d1 = nir + red
  d2 = green + nir
  ok1 = d1 NE 0.0
  ok2 = d2 NE 0.0
  ndvi[WHERE(ok1)] = (nir[WHERE(ok1)] - red[WHERE(ok1)]) / d1[WHERE(ok1)]
  ndwi[WHERE(ok2)] = (green[WHERE(ok2)] - nir[WHERE(ok2)]) / d2[WHERE(ok2)]

  stack = FLTARR(ns, nl, 3)
  stack[*, *, 0] = ndvi
  stack[*, *, 1] = ndwi
  stack[*, *, 2] = swir

  ENVI_WRITE_ENVI_FILE, out_file, stack, /FLOAT, NB=3, MAP_INFO=map_info

  ENVI_OPEN_FILE, out_file, R_FID=r_fid
  RETURN, r_fid
END

FUNCTION hw3_read_class, r_fid, ns, nl
  ENVI_FILE_QUERY, r_fid, NS=ns2, NL=nl2
  dims = [-1, 0, ns - 1, 0, nl - 1]
  RETURN, ENVI_GET_DATA(fid=r_fid, dims=dims, pos=0)
END

PRO hw3_export_tiff, source, tiff_path
  ; source 可为 fid 或 dat 路径，导出 GeoTIFF
  IF SIZE(source, /TNAME) EQ 'STRING' THEN BEGIN
    ENVI_OPEN_FILE, source, R_FID=fid
    need_close = 1
  ENDIF ELSE BEGIN
    fid = source
    need_close = 0
  ENDELSE

  ENVI_EXPORT_ENVI_DATA, fid, tiff_path, /TIFF

  IF need_close THEN ENVI_FILE_MNG, id=fid, /REMOVE
END

FUNCTION hw3_dtype_name, dt
  names = ['byte', 'int16', 'int32', 'float32', 'float64', $
           'uint16', 'uint32', 'int64', 'uint64', 'dbl']
  IF (dt GE 0) AND (dt LT N_ELEMENTS(names)) THEN $
    RETURN, names[dt]
  RETURN, 'unknown'
END
