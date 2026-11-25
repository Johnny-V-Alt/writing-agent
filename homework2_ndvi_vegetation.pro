;+
; 第2题：NDVI 植被提取与统计分析
; 功能：
;   (1) 读取多波段影像并查询基本信息
;   (2) 计算 NDVI
;   (3) 阈值二值化提取植被
;   (4) 在原 RGB 上仅显示植被，非植被置黑
;   (5) 统计植被像元数、面积(km²)、覆盖比例
;
; 解题思路：
;   1. ENVI_FILE_QUERY 获取行列、波段、投影、数据类型
;   2. NDVI = (NIR - Red) / (NIR + Red)，注意分母为 0 的像元
;   3. 对有效 NDVI 做直方图，用 Otsu 大津法自动求最优分割阈值
;   4. RGB 三波段做简单拉伸后，用掩膜保留植被像元（NDVI >= 自动阈值）
;   5. 面积 = 植被像元数 × 像元面积；30 m 分辨率 => 900 m²/像元
;-
PRO homework2_ndvi_vegetation

  COMPILE_OPT IDL2

  ;---------- 用户参数 ----------
  input_file  = 'D:\data\scene.tif'
  output_dir  = 'D:\data\output\hw2\'
  pixel_size  = 30.0          ; 空间分辨率（米）
  n_hist_bins = 256           ; Otsu 直方图分箱数

  ; Landsat 8 波段（1-based）
  band_red = 4
  band_nir = 5
  band_r   = 4
  band_g   = 3
  band_b   = 2

  IF ~FILE_TEST(output_dir, /DIRECTORY) THEN FILE_MKDIR, output_dir

  ;---------- 打开并查询影像 ----------
  ENVI_OPEN_FILE, input_file, R_FID=fid
  IF fid EQ -1 THEN BEGIN
    PRINT, '无法打开文件: ', input_file
    RETURN
  ENDIF

  ENVI_FILE_QUERY, fid, NS=ns, NL=nl, NB=nb, DATA_TYPE=dt, $
    MAP_INFO=map_info, FNAME=fname

  PRINT, '========== 影像基本信息 =========='
  PRINT, '文件路径 : ', input_file
  PRINT, '文件名   : ', fname
  PRINT, '行数     : ', nl
  PRINT, '列数     : ', ns
  PRINT, '波段数   : ', nb
  PRINT, '数据类型 : ', hw2_dtype_name(dt)
  IF map_info NE !NULL THEN BEGIN
    PRINT, '投影信息 : ', map_info.PROJECTION.NAME
    IF TAG_EXIST(map_info, 'UTM_ZONE') THEN $
      PRINT, 'UTM Zone : ', map_info.UTM_ZONE
  ENDIF ELSE BEGIN
    PRINT, '投影信息 : 未记录'
  ENDELSE
  PRINT, '=================================='

  dims = [-1, 0, ns - 1, 0, nl - 1]

  red = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=band_red - 1))
  nir = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=band_nir - 1))
  r   = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=band_r   - 1))
  g   = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=band_g   - 1))
  b   = FLOAT(ENVI_GET_DATA(fid=fid, dims=dims, pos=band_b   - 1))

  ENVI_FILE_MNG, id=fid, /REMOVE

  ;---------- 计算 NDVI ----------
  denom = nir + red
  ndvi  = FLTARR(ns, nl)
  ok    = denom NE 0.0
  ndvi[WHERE(ok)] = (nir[WHERE(ok)] - red[WHERE(ok)]) / denom[WHERE(ok)]
  ndvi[WHERE(~ok)] = !VALUES.F_NAN

  ; 保存 NDVI 栅格（ENVI 格式）
  ndvi_out = output_dir + 'NDVI.dat'
  ENVI_WRITE_ENVI_FILE, ndvi_out, ndvi, /FLOAT

  ;---------- Otsu 自动阈值 ----------
  ndvi_thresh = hw2_otsu_threshold(ndvi, N_BINS=n_hist_bins)
  PRINT, ''
  PRINT, '自动阈值方法: Otsu 大津法（最大化类间方差）'
  PRINT, '自动求得 NDVI 阈值: ', ndvi_thresh, FORMAT='(F8.4)'

  ;---------- 植被掩膜（NDVI >= 自动阈值）----------
  veg_mask = (ndvi GE ndvi_thresh) AND FINITE(ndvi)
  veg_mask = BYTE(veg_mask)

  mask_out = output_dir + 'Vegetation_Mask.dat'
  ENVI_WRITE_ENVI_FILE, mask_out, veg_mask, /BYTE

  ;---------- 仅显示植被区域的 RGB ----------
  r_s = hw2_simple_stretch(r)
  g_s = hw2_simple_stretch(g)
  b_s = hw2_simple_stretch(b)

  r_show = r_s * veg_mask
  g_show = g_s * veg_mask
  b_show = b_s * veg_mask

  rgb = BYTARR(3, ns, nl)
  rgb[0, *, *] = r_show
  rgb[1, *, *] = g_show
  rgb[2, *, *] = b_show

  png_out = output_dir + 'Vegetation_RGB.png'
  WRITE_PNG, png_out, rgb

  ;---------- 统计分析 ----------
  total_pixels = LONG(ns) * LONG(nl)
  veg_pixels   = TOTAL(veg_mask)
  veg_ratio    = FLOAT(veg_pixels) / FLOAT(total_pixels) * 100.0

  ; 像元面积 m² -> km²
  pixel_area_m2 = pixel_size * pixel_size
  veg_area_km2  = FLOAT(veg_pixels) * pixel_area_m2 / 1.0E6

  PRINT, ''
  PRINT, '========== 植被统计结果 =========='
  PRINT, 'NDVI 自动阈值    : ', ndvi_thresh, FORMAT='(F8.4)'
  PRINT, '总像元数         : ', total_pixels
  PRINT, '植被像元数       : ', veg_pixels
  PRINT, '植被覆盖比例 (%) : ', veg_ratio, FORMAT='(F8.4)'
  PRINT, '植被覆盖面积 km² : ', veg_area_km2, FORMAT='(F12.4)'
  PRINT, '结果已保存至     : ', output_dir
  PRINT, '=================================='

END

FUNCTION hw2_dtype_name, dt
  names = ['byte', 'int16', 'int32', 'float32', 'float64', $
           'uint16', 'uint32', 'int64', 'uint64', 'dbl']
  IF (dt GE 0) AND (dt LT N_ELEMENTS(names)) THEN $
    RETURN, names[dt]
  RETURN, 'unknown(' + STRING(dt) + ')'
END

FUNCTION hw2_simple_stretch, band
  data = FLOAT(band)
  lo = MIN(data, /NAN)
  hi = MAX(data, /NAN)
  IF hi LE lo THEN hi = lo + 1.0
  out = (data - lo) / (hi - lo) * 255.0
  RETURN, BYTE(out > 0 < 255)
END

;+
; Otsu 大津法：在 NDVI 直方图上搜索使类间方差最大的阈值
; 假设 NDVI 呈植被/非植被双峰分布，高值侧为植被
;-
FUNCTION hw2_otsu_threshold, ndvi, N_BINS=n_bins

  IF N_ELEMENTS(n_bins) EQ 0 THEN n_bins = 256

  valid = ndvi[WHERE(FINITE(ndvi))]
  n = N_ELEMENTS(valid)
  IF n EQ 0 THEN RETURN, 0.30

  minv = MIN(valid)
  maxv = MAX(valid)
  IF maxv LE minv THEN RETURN, minv

  hist = HISTOGRAM(valid, MIN=minv, MAX=maxv, NBINS=n_bins, LOCATIONS=loc)
  bin_w = (maxv - minv) / FLOAT(n_bins)

  total   = TOTAL(hist, /DOUBLE)
  sum_all = TOTAL(DOUBLE(loc) * DOUBLE(hist))

  sum_lo = 0.0D
  w_lo   = 0.0D
  max_var = 0.0D
  best_t  = loc[0] + bin_w * 0.5D

  FOR t = 0L, n_bins - 2L DO BEGIN
    w_lo = w_lo + DOUBLE(hist[t])
    IF w_lo LE 0.0D THEN CONTINUE
    w_hi = total - w_lo
    IF w_hi LE 0.0D THEN BREAK

    sum_lo = sum_lo + DOUBLE(loc[t]) * DOUBLE(hist[t])
    mu_lo  = sum_lo / w_lo
    mu_hi  = (sum_all - sum_lo) / w_hi
    var_between = w_lo * w_hi * (mu_lo - mu_hi)^2

    IF var_between GT max_var THEN BEGIN
      max_var = var_between
      best_t  = loc[t] + bin_w * 0.5D
    ENDIF
  ENDFOR

  RETURN, FLOAT(best_t)

END
