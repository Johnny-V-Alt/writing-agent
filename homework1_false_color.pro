;+
; 第1题：批量假彩色合成与5%线性拉伸
; 功能：
;   (1) 遍历指定目录下多景多波段影像
;   (2) 合成标准假彩色（NIR-Red-Green）
;   (3) 各波段5%~95%分位数线性拉伸至0-255
;   (4) 保存8位PNG，文件名 JCS_编号.png
;
; 解题思路：
;   1. 用 FILE_SEARCH 递归查找目录中的 ENVI/GeoTIFF 等栅格文件
;   2. ENVI_OPEN_FILE + ENVI_GET_DATA 按景读取全波段数据
;   3. 假彩色取近红外、红、绿三波段叠成 RGB（Landsat 8 默认 5/4/3）
;   4. 对每个 RGB 波段分别排序取 5%、95% 分位，线性映射到 byte
;   5. WRITE_PNG 写出结果，编号按处理顺序从 1 递增
;
; 运行前请修改下方路径与波段号以匹配自己的数据
;-

PRO homework1_false_color

  COMPILE_OPT IDL2

  ;---------- 用户参数 ----------
  input_dir  = 'D:\data\scenes\'          ; 多景数据所在目录
  output_dir = 'D:\data\output\hw1\'      ; PNG 输出目录

  ; Landsat 8 OLI 标准假彩色波段（1-based）：NIR, Red, Green
  band_nir   = 5
  band_red   = 4
  band_green = 3

  ; 支持的影像扩展名
  patterns = ['*.tif', '*.TIF', '*.dat', '*.img', '*.IMG']

  ;---------- 准备输出目录 ----------
  IF ~FILE_TEST(output_dir, /DIRECTORY) THEN FILE_MKDIR, output_dir

  ;---------- 收集待处理文件 ----------
  file_list = !NULL
  FOREACH pat, patterns DO BEGIN
    found = FILE_SEARCH(input_dir, pat, /FOLD_CASE)
    IF N_ELEMENTS(found) GT 0 THEN $
      file_list = [file_list, found]
  ENDFOREACH

  IF N_ELEMENTS(file_list) EQ 0 THEN BEGIN
    PRINT, '错误：在目录中未找到影像文件 -> ', input_dir
    RETURN
  ENDIF

  ; 去重并排序，保证编号稳定
  file_list = file_list[UNIQ(file_list, SORT(file_list))]
  n_files   = N_ELEMENTS(file_list)

  PRINT, '共找到 ', n_files, ' 景数据，开始批处理...'

  ;---------- 逐景处理 ----------
  FOR i = 0, n_files - 1 DO BEGIN

    in_file = file_list[i]
    PRINT, '处理第 ', i + 1, ' 景: ', FILE_BASENAME(in_file)

    ; 打开影像
    ENVI_OPEN_FILE, in_file, R_FID=fid
    IF fid EQ -1 THEN BEGIN
      PRINT, '  跳过：无法打开 ', in_file
      CONTINUE
    ENDIF

    ENVI_FILE_QUERY, fid, NS=ns, NL=nl, NB=nb, DATA_TYPE=dt
    IF (band_nir GT nb) OR (band_red GT nb) OR (band_green GT nb) THEN BEGIN
      PRINT, '  跳过：波段号超出范围，该影像仅 ', nb, ' 个波段'
      ENVI_FILE_MNG, id=fid, /REMOVE
      CONTINUE
    ENDIF

    dims = [-1, 0, ns - 1, 0, nl - 1]

    ; 读取假彩色三波段
    nir   = ENVI_GET_DATA(fid=fid, dims=dims, pos=band_nir  - 1)
    red   = ENVI_GET_DATA(fid=fid, dims=dims, pos=band_red  - 1)
    green = ENVI_GET_DATA(fid=fid, dims=dims, pos=band_green - 1)

    ENVI_FILE_MNG, id=fid, /REMOVE

    ; 转为浮点便于拉伸
    nir   = FLOAT(nir)
    red   = FLOAT(red)
    green = FLOAT(green)

    ; 5% 线性拉伸（逐波段）
    nir_s   = hw1_percentile_stretch(nir,   5.0, 95.0)
    red_s   = hw1_percentile_stretch(red,   5.0, 95.0)
    green_s = hw1_percentile_stretch(green, 5.0, 95.0)

    ; 组合为 [3, ncol, nrow] 供 WRITE_PNG
    rgb = BYTARR(3, ns, nl)
    rgb[0, *, *] = nir_s
    rgb[1, *, *] = red_s
    rgb[2, *, *] = green_s

    out_name = output_dir + 'JCS_' + STRING(i + 1, FORMAT='(I0)') + '.png'
    WRITE_PNG, out_name, rgb
    PRINT, '  已保存: ', out_name

  ENDFOR

  PRINT, '全部处理完成。'

END

;+
; 对单波段做 percentile 线性拉伸到 0~255（byte）
;-
FUNCTION hw1_percentile_stretch, band, p_low, p_high

  data = FLOAT(band)
  valid = FINITE(data)
  IF TOTAL(valid) EQ 0 THEN RETURN, BYTARR(SIZE(band, /DIMENSIONS))

  vals = data[WHERE(valid)]
  vals = SORT(vals)
  n    = N_ELEMENTS(vals)

  idx_lo = ROUND((p_low  / 100.0) * (n - 1))
  idx_hi = ROUND((p_high / 100.0) * (n - 1))
  lo = vals[idx_lo]
  hi = vals[idx_hi]

  IF hi LE lo THEN hi = lo + 1.0

  out = (data - lo) / (hi - lo) * 255.0
  out = out > 0.0 < 255.0
  RETURN, BYTE(out)

END
